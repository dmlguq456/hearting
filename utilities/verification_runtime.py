"""Local-only verification contracts and their local execution intent.

Sealed lab HTML verification, code test stages and standalone verification
units can bind and connect on localhost with outbound networking denied.
Intent comes from the sealed node. No route or user config is rewritten.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import sys


def lab_browser_node(route: dict, node_id: str | None) -> dict | None:
    node = next((n for n in route.get("nodes", ())
                 if isinstance(n, dict) and n.get("id") == node_id), None)
    if (route.get("capability") != "autopilot-lab" or node is None
            or node.get("completion_gate") != "lab-independent-verify"
            or node.get("kind") != "review-worker" or node.get("unit") != "qa/test"
            or node.get("commit_expected") is not False
            or not {"report/index.html", "report/report_manifest.json"}
                .issubset(node.get("inputs") or ())):
        return None
    return node


# Stages whose approved verification runs tests. Derived from the sealed node's
# completion gate, so already-sealed routes qualify without resealing.
_APPROVED_TEST_GATES = frozenset({"code-execute", "code-test"})
_VERIFICATION_UNITS = frozenset({"qa/test", "qa/code-review"})
_RUN_ID = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
_LOOPBACK = frozenset({"127.0.0.1", "::1"})


def _node(route: dict, node_id: str | None) -> dict | None:
    return next((n for n in route.get("nodes", ())
                 if isinstance(n, dict) and n.get("id") == node_id), None)


def verification_unit_node(route: dict, node_id: str | None) -> dict | None:
    """The standalone test or code-review leg has only its own verification scope."""
    node = _node(route, node_id)
    if (node is None or route.get("capability") != "unit"
            or node.get("completion_gate") != "unit-complete"
            or node.get("unit") not in _VERIFICATION_UNITS
            or node.get("commit_expected") is not False):
        return None
    return node


def approved_test_node(route: dict, node_id: str | None) -> dict | None:
    """Sealed check that can run tests without resealing the route."""
    node = _node(route, node_id)
    if node is not None and node.get("completion_gate") in _APPROVED_TEST_GATES:
        return node
    return verification_unit_node(route, node_id)


def host_check_kind(command) -> str | None:
    """Recognize a single read-only payload, never a shell or a multi-target query."""
    if not isinstance(command, (list, tuple)) or not all(isinstance(arg, str) for arg in command):
        return None

    def port(value):
        return re.fullmatch(r"[1-9][0-9]{0,4}", value) and int(value) <= 65535

    match list(command):
        case ["nvidia-smi", "-i", index] if re.fullmatch(r"[0-9]{1,5}", index):
            return "gpu"
        case ["nc", flags, "-w", seconds, host, number] if (
                flags in {"-z", "-zv"} and host in _LOOPBACK and port(number)
                and re.fullmatch(r"[1-9]|10", seconds)):
            return "tcp"
        case ["adb", "-H", host, "-P", number, "-s", serial, "get-state"] if (
                host in _LOOPBACK and port(number)
                and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", serial)):
            return "adb-state"
    return None


def host_check_payload(command):
    """Keep ADB get-state read-only even when the server is absent or mismatched."""
    if host_check_kind(command) != "adb-state":
        return command
    # The stock client may start or replace its server during version negotiation.
    # Send only the serial-specific read request to the already running server.
    query = """\
import socket
import sys

host, port, serial = sys.argv[1:]
request = f"host-serial:{serial}:get-state".encode("ascii")
with socket.create_connection((host, int(port)), timeout=5) as connection:
    connection.sendall(f"{len(request):04x}".encode("ascii") + request)
    with connection.makefile("rb") as reply:
        status, length = reply.read(4), reply.read(4)
        if status not in (b"OKAY", b"FAIL") or len(length) != 4:
            raise SystemExit("invalid ADB get-state response")
        size = int(length, 16)
        if not 0 < size <= 1024:
            raise SystemExit("invalid ADB get-state length")
        value = reply.read(size)
        if len(value) != size:
            raise SystemExit("incomplete ADB get-state response")
        if status == b"FAIL":
            raise SystemExit(value.decode("utf-8", errors="replace"))
        print(value.decode("ascii"))
"""
    return [sys.executable, "-I", "-c", query, command[2], command[4], command[6]]


def host_check_commands(agent_home: Path, unit: str, *, field: str = "code") -> dict:
    """Existing commands the requesting session uses with its approved host node."""
    runner = shlex.join(["python3", str(agent_home / "utilities/resource-runner.py")])
    compose = shlex.join(["python3", str(agent_home / "utilities/capability-route.py")])
    return {
        "parent_host_start": f"{runner} start --run-id <run-id> -- <approved read-only argv>",
        "unit_compose": f"{compose} compose --start --unit {unit} --field {shlex.quote(field)} --parent-cycle <host-cycle-id> "
                        "--prompt-file <brief>",
        "brief_line": "Host check: <run-id>",
        "supported_argv": ["nc -zv -w 5 127.0.0.1 <port>",
                           "adb -H 127.0.0.1 -P <port> -s <serial> get-state",
                           "nvidia-smi -i <index>"],
    }


def gpu_device_handoff(command, exit_code: int) -> dict | None:
    """Report how the caller can finish the same query on the approved host."""
    if exit_code != 9 or host_check_kind(command) != "gpu":
        return None
    try:
        Path("/dev/nvidiactl").stat()
    except FileNotFoundError:
        start = ["python3", str(Path(__file__).with_name("resource-runner.py")),
                 "start", "--run-id", f"gpu-check-{command[2]}", "--", *command]
        return {"verification_reason": "gpu-device-not-visible",
                "host_handoff": "requesting-session-approved-host-run",
                "parent_host_start": shlex.join(start)}
    except OSError:
        return None
    return None


def parent_host_check_input(route: dict, jobs) -> dict | None:
    """Project just the caller-selected observation from the existing parent cycle."""
    cycle_id = route.get("parent_cycle_id")
    brief = (route.get("work_request") or {}).get("text", "")
    lines = [line for line in brief.splitlines() if line.startswith("Host check: ")]
    if not cycle_id or not jobs or len(lines) != 1:
        return None
    run_id = lines[0].removeprefix("Host check: ")
    if not re.fullmatch(_RUN_ID, run_id):
        return None

    from artifact_producer import _cycle_artifacts_dir, read_cycle_record
    from artifact_context import resolve_context
    from dispatch_resource_wait import resource_binding_matches, supervisor
    from execution_access import _read_bounded_regular_file
    from gpu_execution_sandbox import host_payload_nodes
    from resource_run_registry import boot_identity, route_registry_path, strict_json_loads
    from route_identity import route_hash

    try:
        root = Path(route["artifact_root"]).resolve(strict=True)
        cycle = read_cycle_record(root, cycle_id)
        output = _cycle_artifacts_dir(root, cycle_id)
        if not cycle or not output or cycle.get("deleted_at"):
            return None
        routes = root / ".runtime" / "routes"
        source = routes / f"{cycle['route_id']}.json"
        if source.parent != routes or source.resolve(strict=True) != source or str(source) != cycle["route_file"]:
            return None
        parent = strict_json_loads(_read_bounded_regular_file(source, 4 * 1024 * 1024))
        if (parent.get("route_id") != cycle["route_id"]
                or parent.get("route_hash") != cycle["route_hash"] or route_hash(parent) != cycle["route_hash"]
                or parent.get("cwd") != route.get("cwd") or parent.get("artifact_root") != str(root)):
            return None
        registry = route_registry_path(output)
        row = strict_json_loads(_read_bounded_regular_file(registry, 4 * 1024 * 1024))["runs"][run_id]
        local = boot_identity()
        code = row.get("exit_code")
        owner = row.get("owner_wait") or {}
        if (not local or any(row.get(key) != value for key, value in local.items())
                or row.get("run_id") != run_id or row.get("route_id") != parent["route_id"]
                or row.get("route") != str(source) or row.get("cwd") != parent["cwd"]
                or row.get("jobs") != str(Path(jobs).resolve(strict=True))
                or row.get("cycle_id") != cycle_id or row.get("artifact_root") != str(root)
                or row.get("resource_policy") != "supervised-owner"
                or owner.get("route_id") != parent["route_id"] or owner.get("route_hash") != parent["route_hash"]
                or row.get("node") not in host_payload_nodes(parent)
                or host_check_kind(row.get("command")) is None
                or row.get("status") not in {"succeeded", "failed"}
                or row.get("observer_of")
                or row.get("cancel_requested") or row.get("parent_close_requested")
                or type(code) is not int or (code == 0) != (row["status"] == "succeeded")):
            return None
        source_context = resolve_context(environ={}, route=parent, route_file=source, node_id=row["node"])
        if source_context.output_dir != output:
            return None
        log = source_context.resolve_output("resource-log", leaf=f"{run_id}.log").path
        sentinel = Path(str(log) + ".exit")
        if (row.get("log") != str(log) or row.get("sentinel") != str(sentinel)
                or log.resolve(strict=True) != log or sentinel.resolve(strict=True) != sentinel
                or not log.is_file() or int(_read_bounded_regular_file(sentinel, 16)) != code):
            return None
        runtime = supervisor()
        watch = runtime.resource_watch_for_run(runtime.ledger_for(parent, jobs), row["node"], registry, run_id)
        if not watch or not resource_binding_matches(watch, row):
            return None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return None
    return {"run_id": run_id, "cycle_id": cycle_id, "argv": row["command"], "exit_code": code, "log": str(log)}


def local_network_projection(route: dict | None, node_id: str | None,
                             harness: str | None, *, sandbox: str | None = None) -> str | None:
    """'native-profile' | 'verification-command' | 'unavailable' | None (not applicable).

    The one place that decides whether a node's localhost-only scope can be
    realized. For a Codex non-lab node, `sandbox` is the runtime sandbox the
    launch will use; the localhost table is realizable only on a
    workspace-write sandbox with named profiles and the checked proxy (the
    `code_stage_profile_config` condition). An unknown sandbox is unavailable.
    """
    if not isinstance(route, dict):
        return None
    node = _node(route, node_id)
    if node is None:
        return None
    lab = lab_browser_node(route, node_id) is not None
    declared = "loopback-listen" in (node.get("runtime_requirements") or ())
    approved = approved_test_node(route, node_id) is not None
    if not (lab or declared or approved):
        return None
    if harness == "codex":
        from codex_permission_profile import local_verification_available
        if lab:
            return "native-profile" if local_verification_available() else "unavailable"
        return ("native-profile" if sandbox == "workspace-write"
                and local_verification_available() else "unavailable")
    if harness in {"claude", "opencode"}:
        # Their checked verification commands use the shared sandbox runner;
        # do not claim that a broad native network switch enforces this scope.
        if lab:
            from codex_permission_profile import local_verification_available
            return "verification-command" if local_verification_available() else "unavailable"
        # Outside a lab there is no enforcing path: a declared requirement is
        # unsupported, and an approved test stage runs as it does today.
        return "unavailable" if declared else None
    return None


def runtime_requirements(route: dict, node_id: str) -> set[str]:
    node = next((n for n in route.get("nodes", ())
                 if isinstance(n, dict) and n.get("id") == node_id), {})
    requirements = set(node.get("runtime_requirements") or ())
    if lab_browser_node(route, node_id) is not None:
        requirements.add("loopback-listen")
    return requirements


def bound_route_node(args, environ=None) -> dict | None:
    """The sealed route and node this attempt is bound to (any node kind)."""
    env = os.environ if environ is None else environ
    route_file = getattr(args, "route_file", None) or env.get("AGENT_ROUTE_FILE")
    node_id = getattr(args, "route_node", None) or env.get("AGENT_ROUTE_NODE")
    if not route_file or not node_id:
        return None
    try:
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(route, dict):
        return None
    for key, env_key in (("route_id", "AGENT_ROUTE_ID"), ("route_hash", "AGENT_ROUTE_HASH")):
        expected = getattr(args, key, None) or env.get(env_key)
        if expected and expected != route.get(key):
            return None
    worktree = getattr(args, "worktree", None) or env.get("AGENT_DISPATCH_WORKTREE")
    if worktree and Path(worktree).resolve() != Path(route.get("cwd", "")).resolve():
        return None
    try:
        return {"route": route, "node_id": node_id,
                "worktree": str(Path(worktree or route["cwd"]).resolve()),
                "artifact_root": str(Path(route["artifact_root"]).resolve())}
    except (KeyError, TypeError, OSError, ValueError):
        return None


def bound_lab_context(args, environ=None) -> dict | None:
    bound = bound_route_node(args, environ)
    if bound is None or lab_browser_node(bound["route"], bound["node_id"]) is None:
        return None
    return bound


def supported_requirements(route: dict, node_id: str, harness: str | None, *,
                           sandbox: str | None = None) -> set[str]:
    """Requirements this runtime can realize for the node (see local_network_projection)."""
    projection = local_network_projection(route, node_id, harness, sandbox=sandbox)
    return ({"loopback-listen"} if projection in {"native-profile", "verification-command"}
            else set())


def review_scope(route, node_id, route_file, environ=None, parent_attempt_id=None):
    """Resolve existing producer ownership before deriving writable directories."""
    env = os.environ if environ is None else environ
    from worker_bootstrap import resolve_node_scope
    scope = resolve_node_scope(route, node_id, env,
        parent_attempt_id=parent_attempt_id or env.get("AGENT_DISPATCH_PARENT_ATTEMPT_ID"),
        route_file=route_file)
    if not scope.output_dir:
        raise ValueError("canonical-review-scope-unbound")
    base = Path(scope.output_dir).resolve()
    artifact = Path(route["artifact_root"]).resolve()
    if base != artifact and artifact not in base.parents:
        raise ValueError("canonical-review-scope-outside-artifact-root")

    def path_for(pattern, *, parent=False):
        value = Path(pattern)
        if value.is_absolute() or ".." in value.parts or "\\" in pattern:
            raise ValueError("canonical-review-scope-invalid")
        parts = []
        wildcard = False
        for part in value.parts:
            if any(c in part for c in "*?["):
                wildcard = True
                break
            parts.append(part)
        if parent and not wildcard:
            parts = parts[:-1]
        if not parts:
            raise ValueError("canonical-review-scope-too-broad")
        result = base.joinpath(*parts)
        current = base
        for part in parts:
            current /= part
            if current.is_symlink():
                raise ValueError("canonical-review-scope-symlink")
        if base not in result.resolve().parents:
            raise ValueError("canonical-review-scope-outside-cycle")
        return result

    own = lab_browser_node(route, node_id)
    writes = sorted({path_for(p, parent=True) for p in (*scope.write_scope, *scope.outputs)})
    if not writes:
        raise ValueError("canonical-review-scope-empty")
    group_dirs = set(writes)
    readonly = set()
    for sibling in route.get("nodes", ()):
        if (sibling.get("id") == node_id or not own.get("parallel_group")
                or sibling.get("parallel_group") != own.get("parallel_group")):
            continue
        for pattern in (*sibling.get("write_scope", ()), *sibling.get("outputs", ())):
            directory = path_for(pattern, parent=True)
            group_dirs.add(directory)
            target = path_for(pattern)
            if any(parent in target.parents for parent in writes):
                readonly.add(target)
    return {"output_dir": str(base), "write_roots": [str(p) for p in writes],
            "group_dirs": [str(p) for p in sorted(group_dirs)],
            "read_only_roots": [str(p) for p in sorted(readonly)]}


def prepare_review_directories(scope):
    # Only declared review parents are materialized; existing payloads and
    # verdict bytes are never rewritten by runtime preparation.
    base = Path(scope["output_dir"]).resolve()
    for raw in scope["group_dirs"]:
        path = Path(raw)
        if base not in path.resolve().parents:
            raise ValueError("canonical-review-scope-outside-cycle")
        current = base
        for part in path.relative_to(base).parts:
            current /= part
            if current.is_symlink():
                raise ValueError("canonical-review-scope-symlink")
        path.mkdir(parents=True, exist_ok=True)


def scoped_write_roots(scope, supplied, environ=None):
    """Keep declared review parents and the caller's existing runtime grants."""
    env = os.environ if environ is None else environ
    available = [Path(root).resolve() for root in supplied]
    result = {Path(root) for root in scope["write_roots"]}
    candidates = []
    if env.get("AGENT_RUNTIME_DIR"):
        candidates.append(Path(env["AGENT_RUNTIME_DIR"]).resolve())
    if env.get("AGENT_DISPATCH_JOBS"):
        candidates.append(Path(env["AGENT_DISPATCH_JOBS"]).resolve().parent)
    for candidate in candidates:
        if any(candidate == root or root in candidate.parents for root in available):
            result.add(candidate)
    from harness_state_roots import spec_grounding_dir
    marker = (spec_grounding_dir(None, env).resolve()
              if any(env.get(key) for key in ("HARNESS_STATE_ROOT", "XDG_STATE_HOME", "HOME")) else None)
    result.update(root for root in available
                  if root.name in {".core-grounding", ".spec-grounding"} or root == marker)
    return [str(p) for p in sorted(result)]


def headless_browser_executable(environ=None) -> str | None:
    env = os.environ if environ is None else environ
    configured = env.get("PLAYWRIGHT_BROWSERS_PATH")
    roots = [Path(configured).expanduser()] if configured and configured != "0" else []
    roots.append(Path(env.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "ms-playwright")
    standard = Path.home() / ".cache" / "ms-playwright"
    if standard not in roots:
        roots.append(standard)
    for root in roots:
        candidates = []
        for pattern in ("chromium_headless_shell-*/*/headless_shell",
                        "chromium_headless_shell-*/*/chrome-headless-shell"):
            for path in root.glob(pattern):
                if path.is_file() and os.access(path, os.X_OK):
                    version = tuple(int(x) for x in re.findall(r"\d+", path.parent.parent.name))
                    candidates.append((version, str(path.resolve())))
        if candidates:
            return max(candidates)[1]
    return None


def assignment_hint(route: dict, node_id: str) -> str:
    if lab_browser_node(route, node_id) is None:
        return ""
    browser = headless_browser_executable()
    launch = (f"Use the existing Playwright headless shell at {browser} "
              "(launch executable_path/executablePath) with a temporary profile. "
              if browser else "Use the installed Playwright headless shell with a temporary profile. ")
    return ("Local verification: source is read-only; the declared canonical review output is writable. "
            "Save that verdict locally before any optional artifact sink. "
            "loopback-listen permits localhost only, with outbound denied. "
            "Keep the local server and browser in one verification command. "
            + launch + "Use the existing verification runner for local checks: python3 "
            + str(Path(__file__).with_name("verification-background-lease.py"))
            + " --timeout <seconds> -- <command>. Keep broad Unix-socket access disabled.\n\n")


def scratch_environment(environ=None):
    """Use the already assigned runtime directory for browser scratch files."""
    env = dict(os.environ if environ is None else environ)
    raw = env.get("AGENT_RUNTIME_DIR")
    if raw:
        root = Path(raw).resolve() / "local-verification"
        for key, leaf in (("TMPDIR", "tmp"), ("XDG_CACHE_HOME", "cache"),
                          ("XDG_CONFIG_HOME", "config"), ("XDG_RUNTIME_DIR", "run")):
            path = root / leaf
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            env[key] = str(path)
    return env


def effective_scope(args, supplied, harness, environ, *, sandbox=None, network=False,
                    read_roots=()):
    """Describe the concrete projection in the existing attempt grant record."""
    bound = bound_lab_context(args, environ)
    if bound is None:
        return _code_stage_scope(args, supplied, harness, environ, sandbox, network, read_roots)
    scope = review_scope(bound["route"], bound["node_id"], args.route_file, environ)
    prepare_review_directories(scope)
    return {"network": "loopback-only", "route_node": bound["node_id"],
            "route_id": bound["route"].get("route_id"), "route_hash": bound["route"].get("route_hash"),
            "projection": "native-profile" if harness == "codex" else "verification-command",
            "write_roots": scoped_write_roots(scope, supplied, environ),
            "read_roots": [bound["worktree"], bound["artifact_root"], *scope["read_only_roots"]]}


def _code_stage_scope(args, supplied, harness, environ, sandbox, network, read_roots):
    """Approved code stage on Codex: record the localhost-only projection, or the unmet fact."""
    if harness != "codex":
        return None
    bound = bound_route_node(args, environ)
    if bound is None or approved_test_node(bound["route"], bound["node_id"]) is None:
        return None
    from codex_permission_profile import code_stage_profile_config
    status = getattr(args, "local_network", None)
    if status is None:
        _profile, status = code_stage_profile_config(
            bound["worktree"], list(supplied), sandbox or getattr(args, "sandbox", None) or "",
            bool(network), route=bound["route"], node_id=bound["node_id"])
    if status == "unavailable":
        args.local_network_unmet = ("loopback-unavailable-codex",)
        return None
    if status != "applied":
        return None
    return {"network": "loopback-only", "route_node": bound["node_id"],
            "route_id": bound["route"].get("route_id"), "route_hash": bound["route"].get("route_hash"),
            "projection": "native-profile",
            "write_roots": sorted({str(Path(root).resolve()) for root in supplied}),
            # Only what the stage was already granted to read; the profile adds no read root.
            "read_roots": sorted({str(Path(root).resolve()) for root in read_roots})}


def verification_command(command, environ=None):
    """Reuse the native command sandbox for the existing bounded runner.

    Claude/OpenCode tool permissions are not an OS network boundary. Their
    local verification command uses the same checked sandbox as Codex, without
    a model call, new worker, user config change or Unix-socket escape.
    """
    from types import SimpleNamespace
    env = dict(os.environ if environ is None else environ)
    bound = bound_lab_context(SimpleNamespace(), env)
    if bound is None:
        return command, env
    from execution_access import AccessContext, load_parent_effective_grant
    jobs = Path(env["AGENT_DISPATCH_JOBS"]).resolve()
    context = AccessContext.build(worktree=bound["worktree"], artifact_root=bound["artifact_root"],
        dispatch_state_root=jobs.parent, agent_home=Path(__file__).resolve().parent.parent, environ=env)
    grant = load_parent_effective_grant(jobs=jobs,
        parent_attempt_id=env["AGENT_DISPATCH_ATTEMPT_ID"], context=context)
    scope = grant.verification_scope
    if (not scope or scope.get("route_node") != bound["node_id"]
            or scope.get("route_id") != bound["route"].get("route_id")
            or scope.get("route_hash") != bound["route"].get("route_hash")):
        raise ValueError("loopback-only-unsupported")
    env = scratch_environment(env)
    if (grant.runtime in {"codex-exec", "codex-app-server"}
            and scope.get("projection") == "native-profile"):
        return command, env  # Already inside that exact attempt's native profile.
    from harness_state_roots import spec_grounding_dir
    marker = spec_grounding_dir(None, env).resolve()
    if marker in grant.writable_roots:
        marker.mkdir(parents=True, exist_ok=True)
    from codex_permission_profile import (verification_profile_config, config_arguments,
                                          LOCAL_VERIFICATION_PROFILE_NAME)
    resolved = review_scope(bound["route"], bound["node_id"], env["AGENT_ROUTE_FILE"], env)
    prepare_review_directories(resolved)
    profile = verification_profile_config(bound["worktree"], list(grant.writable_roots),
        env["AGENT_ROUTE_FILE"], bound["node_id"], environ=env)
    if profile is None:
        raise ValueError("loopback-only-unsupported")
    return ["codex", "sandbox", "--include-managed-config", "-C", os.getcwd(),
            "-P", LOCAL_VERIFICATION_PROFILE_NAME, *config_arguments(profile), "--", *command], env
