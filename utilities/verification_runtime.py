"""Local-only verification contracts and their local execution intent.

The approved `code-execute`/`code-test` stages, and lab report verification on a
route sealed before that stage declared `compute-hosts`, share one meaning:
localhost bind and connect with outbound network denied.
Standalone QA units on Linux can use loopback inside their own command
namespace. Intent is derived from the sealed route and node.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys


def _lab_verify_node(route: dict, node_id: str | None) -> dict | None:
    """The lab stage that verifies the finished report, whatever access it runs with."""
    node = _node(route, node_id)
    if (route.get("capability") != "autopilot-lab" or node is None
            or node.get("completion_gate") != "lab-independent-verify"
            or node.get("kind") != "review-worker" or node.get("unit") != "qa/test"
            or node.get("commit_expected") is not False
            or not {"report/index.html", "report/report_manifest.json"}
                .issubset(node.get("inputs") or ())):
        return None
    return node


def lab_browser_node(route: dict, node_id: str | None) -> dict | None:
    """That stage on a route composed before it declared `compute-hosts`: source read-only, localhost only.

    A new route always seals the stage as a compute node, with the access `run-verify` has. A seal that
    leaves it out, or no seal at all, is an older route: the current catalog never widens it."""
    sealed = route.get("codex_execution_sandbox")
    if isinstance(sealed, dict) and node_id in (sealed.get("gpu_resource_nodes") or ()):
        return None
    return _lab_verify_node(route, node_id)


# Stages whose approved verification runs tests. Derived from the sealed node's
# completion gate, so already-sealed routes qualify without resealing.
_APPROVED_TEST_GATES = frozenset({"code-execute", "code-test"})


def _node(route: dict, node_id: str | None) -> dict | None:
    return next((n for n in route.get("nodes", ())
                 if isinstance(n, dict) and n.get("id") == node_id), None)


def approved_test_node(route: dict, node_id: str | None) -> dict | None:
    """Sealed stage whose approved verification runs tests (no reseal, no new input)."""
    node = _node(route, node_id)
    if node is not None and node.get("completion_gate") in _APPROVED_TEST_GATES:
        return node
    return verification_unit_node(route, node_id)


def verification_unit_node(route: dict, node_id: str | None) -> dict | None:
    """Linux alone isolates the command's loopback from host listeners."""
    if sys.platform != "linux" or route.get("capability") != "unit" or node_id != "unit":
        return None
    node = _node(route, node_id)
    if (node is None or node.get("completion_gate") != "unit-complete"
            or node.get("unit") not in {"qa/test", "qa/code-review"}
            or node.get("commit_expected") is not False):
        return None
    return node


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


def bound_verification_unit(args) -> dict | None:
    """Select the same standalone scope for the non-Git write profile."""
    if sys.platform != "linux":
        return None
    bound = bound_route_node(args)
    if bound and bound["node_id"] == "unit" and \
            verification_unit_node(bound["route"], bound["node_id"]) is not None:
        return bound
    return None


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


def _granted(path: Path, roots) -> bool:
    return any(path == root or root in path.parents for root in roots)


def scoped_write_roots(scope, supplied, environ=None):
    """Keep declared review parents and the caller's existing runtime grants."""
    env = os.environ if environ is None else environ
    available = [Path(root).resolve() for root in supplied]
    result = {Path(root) for root in scope["write_roots"]}
    candidates = [Path(env[key]).resolve() for key in ("AGENT_RUNTIME_DIR", "TMPDIR") if env.get(key)]
    if env.get("AGENT_DISPATCH_JOBS"):
        candidates.append(Path(env["AGENT_DISPATCH_JOBS"]).resolve().parent)
    result.update(candidate for candidate in candidates if _granted(candidate, available))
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
    if _lab_verify_node(route, node_id) is None:
        return ""
    narrow = lab_browser_node(route, node_id) is not None
    browser = headless_browser_executable()
    launch = (f"Use the existing Playwright headless shell at {browser} "
              "(launch executable_path/executablePath) with a temporary profile. "
              if browser else "Use the installed Playwright headless shell with a temporary profile. ")
    return (("Local verification: source is read-only; the declared canonical review output is writable. "
             if narrow else "Local verification: leave the source unchanged and write only the declared canonical "
             "review output. ")
            + "Save that verdict locally before any optional artifact sink. "
            + ("loopback-listen permits localhost only, with outbound denied. " if narrow else "")
            + "Keep the local server and browser in one verification command. "
            + launch + "Use the existing verification runner for local checks: python3 "
            + str(Path(__file__).with_name("verification-background-lease.py"))
            + " --timeout <seconds> -- <command>."
            + (" Keep broad Unix-socket access disabled." if narrow else "") + "\n\n")


def scratch_environment(environ=None, *, writable_roots=()):
    """Keep browser scratch in the worker's own local temp folder when this launch may write it.

    The runtime directory can lie on a network disk, where a file still open blocks removal."""
    env = dict(os.environ if environ is None else environ)
    temp = env.get("TMPDIR")
    own = bool(temp) and _granted(Path(temp).resolve(), [Path(root).resolve() for root in writable_roots])
    raw = temp if own else env.get("AGENT_RUNTIME_DIR")
    if raw:
        root = Path(raw).resolve() / "local-verification"
        for key, leaf in (("TMPDIR", "tmp"), ("XDG_CACHE_HOME", "cache"),
                          ("XDG_CONFIG_HOME", "config"), ("XDG_RUNTIME_DIR", "run")):
            if own and key == "TMPDIR":
                continue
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


def gpu_device_not_visible(command, exit_code: int) -> bool:
    """Distinguish missing NVIDIA device nodes from other command failures."""
    if sys.platform != "linux" or exit_code != 9 or Path(command[0]).name != "nvidia-smi":
        return False
    try:
        Path("/dev/nvidiactl").stat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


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
    env = scratch_environment(env, writable_roots=grant.writable_roots)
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
