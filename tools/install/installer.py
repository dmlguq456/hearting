#!/usr/bin/env python3
"""Runtime-neutral ``harness`` installer CLI.

Subcommand tree:
  install [claude|codex|opencode|all]
  verify  [claude|codex|opencode|all]
  update  [--reapply]
  status
  uninstall [runtime]

The installer PRD is the source of truth. This module owns command parsing,
exit codes, and JSON output while helper modules own projection and drift logic.
It depends only on the Python standard library.
"""
import sys
import os
import json
import argparse
import shutil
import subprocess
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

import paths
import projector
import manifest
import verifier
import bootstrap
import runtime_activation
import extensions
import distribution
import codex_launcher
import design_tools_install
import routing_config
import harness_connect
import report_bundle_config
import memory_sync_config
import compute_hosts_config
import fleet_config
import herdr_integration
import user_config
import personal_setup
import host_probes
import node_runtime
import safe_fs
import model_settings
import herdr_recovery
import session_shell_install
from drivers import get_driver, RUNTIMES
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "utilities"))
from command_names import CommandParser


def _ui_text(key, *, declared=False):
    """One line from the shared catalog; English fallback when it is unavailable."""
    try:
        catalog = Path(__file__).resolve().parents[1] / "i18n"
        if str(catalog) not in sys.path:
            sys.path.insert(0, str(catalog))
        import ui_text

        return ui_text.translator()(key) if declared else ui_text.text(key)
    except Exception:  # a missing catalog never blocks an install
        return None


def _ensure_herdr_history_key(launcher_results, *, dry_run=False):
    if fleet_config.herdr_disconnected():   # `hearting disconnect herdr`; only connect undoes it
        return {"status": "skipped-disconnected", "changed": False}
    row = next((item for item in launcher_results if item.get("name") == "hearting"), None)
    allowed = {"created", "unchanged", "migrated-legacy"}
    if dry_run:
        allowed |= {"planned", "planned-migration"}
    if not row or row.get("status") not in allowed:
        return {"status": "skipped-launcher", "changed": False}
    target = Path(row.get("target") or (Path.home() / ".local/bin/hearting"))
    if not dry_run and (not target.is_symlink() or not target.exists()):
        return {"status": "skipped-launcher", "changed": False}
    return herdr_integration.ensure_history_key(str(target), dry_run=dry_run)


def _hang_herdr_history_key():
    """The same key, for `hearting connect`: the launchers stand already."""
    return _ensure_herdr_history_key(bootstrap.install_launchers(dry_run=True))


def _autostart_text(result):
    return result["status"] + (f" ({result['detail']})" if result["detail"] else "")


# Exit codes map one-to-one to the PRD CLI table.
EXIT_OK = 0
EXIT_FAIL = 1
EXIT_VERIFY_FAIL = 2
EXIT_BLOCKED = 3
EXIT_DRIFT = 4
EXIT_USAGE = 64


class _UsageExitParser(CommandParser):
    """Use the PRD usage exit code 64 instead of argparse's default 2."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


def build_parser():
    p = _UsageExitParser(
        prog="harness",
        description=(
            "hearting installer — immutable local snapshots by default; "
            "linked checkouts are an explicit maintainer debug mode."
        ),
    )
    # Common options inherited by all subcommands.
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    common.add_argument(
        "--runtime", action="append", choices=RUNTIMES, dest="runtimes",
        help="Target runtime (repeatable); defaults to the positional target or all runtimes "
             "(verify: the runtimes installed in this scope).",
    )
    common.add_argument("--scope", choices=["global", "project"], default="global")
    common.add_argument("--dry-run", action="store_true", help="Print the plan without applying it")
    common.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    common.add_argument("--yes", action="store_true", help="Skip interactive confirmation")
    common.add_argument("--plugin", action="store_true", help="Use the plugin-channel marketplace wrapper")

    sub = p.add_subparsers(dest="command", required=True, parser_class=_UsageExitParser)

    p_install = sub.add_parser("install", parents=[common], help="Install projections, runtime-owned surfaces, and manifests")
    p_install.add_argument("target", nargs="?", choices=[*RUNTIMES, "all"], default="all")
    p_install.add_argument(
        "--report-bundle-root",
        help="Absolute report bundle store; initialized once and then user-owned",
    )

    p_verify = sub.add_parser("verify", parents=[common], help="Run the automated Migration Order checks")
    p_verify.add_argument("target", nargs="?", choices=[*RUNTIMES, "all"], default=None)

    p_update = sub.add_parser(
        "update",
        parents=[common],
        help="Update a managed release or inspect/reapply local projection drift",
    )
    p_update.add_argument("--reapply", action="store_true", help="Reapply local patches to new files")
    p_update.add_argument(
        "--version",
        default=None,
        help="Managed release tag, or latest to leave a pin",
    )
    p_update.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)
    p_update.add_argument(
        "--force-prune-unproven",
        action="store_true",
        help="Delete superseded releases whose dispatch-state migration could not be "
        "proven, after committing a non-recoverable gap record for each (SD-115)",
    )

    sub.add_parser("status", parents=[common], help="Summarize installation channels, versions, and drift")

    p_uninstall = sub.add_parser(
        "uninstall", parents=[common],
        help="Remove runtime-owned files; a full global uninstall also removes managed Fleet commands",
    )
    p_uninstall.add_argument("target", nargs="?", choices=[*RUNTIMES, "all"], default=None)

    # Which agent CLIs Hearting may give work to: `harnesses.enabled`, by name.
    p_connect = sub.add_parser(
        "connect", help="Show each agent CLI's install, sign-in and connection, and Herdr's, or connect one, or Cairn")
    p_connect.add_argument("harness", nargs="?", choices=[*RUNTIMES, "herdr", "cairn"])
    p_connect.add_argument("--server", help="cairn: the registered server whose Cairn to use, when several have one")
    p_connect.add_argument("--first", nargs="+", choices=RUNTIMES, help=argparse.SUPPRESS)  # the release installer's last step
    p_connect.add_argument("--json", action="store_true")
    p_disconnect = sub.add_parser(
        "disconnect", help="Stop giving new work to one agent CLI, take Hearting's key and boot start out of Herdr, "
                           "or stop handing pages to Cairn")
    p_disconnect.add_argument("harness", choices=[*RUNTIMES, "herdr", "cairn"])
    p_disconnect.add_argument("--json", action="store_true")

    # Memory exchange policy: one portable file every adapter reads, plus the
    # one-shot join that turns a fresh store into a member of that exchange.
    p_memory = sub.add_parser(
        "memory", help="Configure and join the shared memory exchange")
    memory_sub = p_memory.add_subparsers(
        dest="memory_command", required=True, parser_class=_UsageExitParser)
    p_memory_join = memory_sub.add_parser(
        "join", help="Record the exchange policy and join this store to it")
    p_memory_join.add_argument("--remote-url", required=True,
                               help="Git remote holding the protected ref")
    p_memory_join.add_argument(
        "--ref", default=memory_sync_config.DEFAULT_REF,
        help=f"Protected ref (default: {memory_sync_config.DEFAULT_REF})")
    p_memory_join.add_argument(
        "--exchange-dir",
        help="Private per-host exchange repository (default: XDG state home)")
    p_memory_join.add_argument("--dry-run", action="store_true",
                               help="Show the policy without writing or joining")
    p_memory_join.add_argument("--json", action="store_true")
    p_memory_status = memory_sub.add_parser(
        "status", help="Show the recorded exchange policy")
    p_memory_status.add_argument("--json", action="store_true")

    # User-owned configuration surfaces: one read-only status view over the
    # registry that install seeds and verify checks.
    p_config = sub.add_parser(
        "config", help="Show every user-owned config file, its state, and how to set it")
    config_sub = p_config.add_subparsers(
        dest="config_command", required=True, parser_class=_UsageExitParser)
    p_config_status = config_sub.add_parser(
        "status", help="List config surfaces with path, state, and next step")
    p_config_status.add_argument("--verbose", action="store_true",
                                 help="Show seeding and absence notes for every surface")
    p_config_status.add_argument("--json", action="store_true")

    # F-99c — the hearting-owned session-name registry. Zero-injection: this never
    # writes a runtime record (`~/.claude/sessions/*.json` etc.), only the hearting
    # side-registry `<dispatch state root>/session-names/<harness>/<session_id>.json`.
    p_session = sub.add_parser(
        "session", help="Move windows to another registered server (move), name a session (name), "
        "and manage the session shell, Herdr's boot start and its recovery")
    session_sub = p_session.add_subparsers(
        dest="session_command", required=True, parser_class=_UsageExitParser)
    p_shell = session_sub.add_parser("shell", help="Manage the native session shell (new installs default on)")
    p_shell.add_argument("action", choices=("enable", "disable", "status"))
    p_shell.add_argument("--dry-run", action="store_true")
    p_shell.add_argument("--json", action="store_true")
    p_autostart = session_sub.add_parser(
        "autostart", help="Start the Herdr server at boot with one systemd user service (default off)")
    p_autostart.add_argument("action", choices=("enable", "disable", "status"))
    p_autostart.add_argument("--dry-run", action="store_true")
    p_autostart.add_argument("--json", action="store_true")
    herdr_recovery.add_parsers(session_sub, _UsageExitParser)
    p_move = session_sub.add_parser(
        "move", help="Move resting windows, conversation and all, to another registered server")
    p_move.add_argument("windows", nargs="*", metavar="window",
                        help="A window, a tab, a number (74) or harness:session id (default: this tab)")
    p_move.add_argument("--to", required=True, metavar="server")
    p_move.add_argument("--dry-run", action="store_true", help="Only say what would be done, or what prevents it")
    p_move.set_defaults(json=False)
    p_session_name = session_sub.add_parser(
        "name", help="Register a display name for a session (F-99c)")
    p_session_name.add_argument("name", help="The display name to register")
    p_session_name.add_argument(
        "--session-id", help="Explicit session id (default: CLAUDE_CODE_SESSION_ID/CODEX_THREAD_ID)")
    p_session_name.add_argument(
        "--harness", choices=("claude", "codex", "opencode"),
        help="Required together with --session-id; inferred otherwise")
    p_session_name.add_argument("--json", action="store_true")

    # Explicit user-owned portable model selection; native runtime settings are separate.
    p_model = sub.add_parser("model", help="Query or edit a runtime's user-owned Hearting model settings")
    model_sub = p_model.add_subparsers(dest="model_command", required=True, parser_class=_UsageExitParser)
    p_model_set = model_sub.add_parser("set", help="Set a model target or the common context window")
    p_model_set.add_argument("harness", choices=RUNTIMES)
    p_model_set.add_argument("target", help="tier/profile/role name, agent/general-purpose, or context-window")
    p_model_set.add_argument("model", help="Model identifier with optional @effort/@variant, profile for agent/general-purpose, or token count for context-window; keep or follow holds or releases the cell's model (the value stays)")
    p_model_set.add_argument("--dry-run", action="store_true")
    p_model_set.add_argument("--json", action="store_true")
    p_model_get = model_sub.add_parser("get", help="Query a resolved common model setting")
    p_model_get.add_argument("harness", choices=RUNTIMES)
    p_model_get.add_argument("target", choices=("context-window",))
    p_model_get.add_argument("--json", action="store_true")

    # Source → active runtime truth.  These parsers intentionally do not inherit
    # the legacy install channel's --plugin option: linked/packaged are mutually
    # exclusive and both are fully local/offline.
    p_runtime = sub.add_parser("runtime", help="Manage the active source, revision, and projection")
    runtime_sub = p_runtime.add_subparsers(
        dest="runtime_command", required=True, parser_class=_UsageExitParser
    )

    def runtime_common(parser, *, require_runtime=False):
        parser.add_argument(
            "--runtime",
            action="append" if require_runtime else "store",
            choices=[*RUNTIMES, "all"],
            required=require_runtime,
            default=None if require_runtime else "all",
        )
        parser.add_argument("--scope", choices=["global", "project"], default="global")
        parser.add_argument("--json", action="store_true")

    p_runtime_status = runtime_sub.add_parser("status", help="Show the active source and freshness")
    runtime_common(p_runtime_status)

    p_runtime_activate = runtime_sub.add_parser(
        "activate",
        help="Activate an immutable packaged snapshot (default) or explicit linked debug source",
    )
    runtime_common(p_runtime_activate, require_runtime=True)
    p_runtime_activate.add_argument(
        "--mode",
        choices=runtime_activation.MODES,
        default="packaged",
        help="packaged (default, session-stable) or linked (explicit live/debug projection)",
    )
    p_runtime_activate.add_argument("--source", help="local canonical repo (default: AGENT_HOME)")
    p_runtime_activate.add_argument(
        "--report-bundle-root",
        help="Absolute report bundle store; initialized once and then user-owned",
    )

    p_runtime_refresh = runtime_sub.add_parser("refresh", help="Refresh the current mode from its local source")
    runtime_common(p_runtime_refresh, require_runtime=True)

    p_runtime_doctor = runtime_sub.add_parser("doctor", help="Diagnose projections, duplicates, and freshness")
    runtime_common(p_runtime_doctor)
    p_runtime_doctor.add_argument("--strict", action="store_true")

    p_extension = sub.add_parser(
        "extension", help="offline instruction-only external extension lifecycle"
    )
    extension_sub = p_extension.add_subparsers(
        dest="extension_command", required=True, parser_class=_UsageExitParser
    )
    p_extension_inspect = extension_sub.add_parser(
        "inspect", help="inspect a local extension source without mutation"
    )
    p_extension_inspect.add_argument("source")
    p_extension_inspect.add_argument("--json", action="store_true")

    p_extension_add = extension_sub.add_parser(
        "add", help="inspect, snapshot, and project a local extension"
    )
    p_extension_add.add_argument("source")
    p_extension_add.add_argument(
        "--runtime",
        action="append",
        choices=[*RUNTIMES, "all"],
        dest="extension_runtimes",
    )
    p_extension_add.add_argument("--json", action="store_true")

    p_extension_update = extension_sub.add_parser(
        "update", help="refresh an installed extension from a local source"
    )
    p_extension_update.add_argument("canonical_id")
    p_extension_update.add_argument("--source")
    p_extension_update.add_argument("--json", action="store_true")

    p_extension_remove = extension_sub.add_parser(
        "remove", help="remove only registry-owned extension projections"
    )
    p_extension_remove.add_argument("canonical_id")
    p_extension_remove.add_argument("--json", action="store_true")

    p_auto_update = sub.add_parser(
        "auto-update", help="Manage the managed-release user scheduler"
    )
    p_auto_update.add_argument("operation", choices=["status", "enable", "disable"])
    p_auto_update.add_argument("--json", action="store_true")

    return p


def installed_runtimes(scope, *, activated_only=False):
    """Return the runtimes installed in ``scope``, in ``RUNTIMES`` order.

    A runtime is installed when it has an activation record or, unless
    ``activated_only``, a legacy copy-install manifest.
    """
    installed = []
    for runtime in RUNTIMES:
        records = [paths.harness_state_dir(runtime, scope) / "activation.json"]
        if not activated_only:
            records.append(manifest._manifest_path(runtime, scope))
        if any(record.exists() or record.is_symlink() for record in records):
            installed.append(runtime)
    return installed


def resolve_runtimes(args, installed_only=False):
    """Combine a positional target and repeated ``--runtime`` options.

    With ``installed_only``, no target or ``all`` names the runtimes installed
    in this scope, so a runtime that was never installed here is not checked
    as a broken one. With none installed it still names every runtime.
    """
    if args.runtimes:
        return list(args.runtimes)
    target = getattr(args, "target", None)
    if target in (None, "all"):
        if installed_only:
            return installed_runtimes(getattr(args, "scope", "global")) or list(RUNTIMES)
        return list(RUNTIMES)
    return [target]


UPDATE_SKIP_HINTS = {
    "missing": "not activated — run: harness runtime activate --runtime {runtime} --mode packaged",
    "linked": "linked to a dev checkout — run: harness runtime refresh --runtime {runtime}",
    "foreign": "points at another source root — run: harness runtime activate "
               "--runtime {runtime} --mode packaged --source {release_root}",
}


def emit(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        for line in result.get("lines", []):
            print(line)
    return result["exit"]


def cmd_model(args):
    if args.model_command == "get":
        try:
            return model_settings.get_context_window(
                args.harness,
                runtime=paths.runtime_home(args.harness, "global"),
                source_root=paths.agent_home(),
            )
        except model_settings.ModelSettingsUsageError as exc:
            return {"operation": "model-context-window-get", "status": "invalid-arguments",
                    "exit": EXIT_USAGE, "runtime": args.harness, "config_path": None,
                    "error": str(exc), "lines": [f"model get: {exc}"]}
        except (model_settings.ModelSettingsError, safe_fs.SafetyError,
                OSError, ValueError) as exc:
            return {"operation": "model-context-window-get", "status": "blocked",
                    "exit": EXIT_BLOCKED, "runtime": args.harness, "config_path": None,
                    "error": str(exc), "lines": [f"model get: blocked: {exc}"]}
    try:
        variant_observation = None
        if (args.harness == "opencode" and args.target != model_settings.GENERAL_PURPOSE
                and args.model != "off" and not (
                model_settings._norm(args.target) == "context-window"
                and "/" not in args.target)):
            utilities = Path(__file__).resolve().parents[2] / "utilities"
            if str(utilities) not in sys.path:
                sys.path.insert(0, str(utilities))
            import opencode_runtime
            variant_observation = opencode_runtime.read_model_catalog()
        result = model_settings.set_model(
            args.harness, args.target, args.model,
            runtime=paths.runtime_home(args.harness, "global"),
            source_root=paths.agent_home(), dry_run=args.dry_run,
            variant_observation=variant_observation,
        )
    except model_settings.ModelSettingsUsageError as exc:
        result = {
            "operation": "model-set", "status": "invalid-arguments", "exit": EXIT_USAGE,
            "runtime": args.harness, "config_path": None, "target": args.target,
            "requested_model": args.model, "changed_keys": [], "backup": None,
            "error": str(exc), "lines": [f"model set: {exc}"],
        }
    except (model_settings.ModelSettingsError, safe_fs.SafetyError,
            OSError, ValueError) as exc:
        result = {
            "operation": "model-set", "status": "blocked", "exit": EXIT_BLOCKED,
            "runtime": args.harness, "config_path": None, "target": args.target,
            "requested_model": args.model, "changed_keys": [], "backup": None,
            "error": str(exc), "lines": [f"model set: {exc}"],
        }
    return result


def _new_global_install(scope):
    # A missing policy on an older install meant native CLI. Preserve it on
    # update, reinstall, or when adding another adapter to that installation.
    state = distribution.state_path()
    return (scope == "global" and not installed_runtimes("global")
            and not state.exists() and not state.is_symlink())


def _ensure_routing(targets, *, dry_run=False):
    """The first policy file names every runtime already installed here, not only the ones this
    command names: an older install without the file keeps giving work to all of them."""
    return routing_config.ensure({*installed_runtimes("global"), *targets}, dry_run=dry_run)


def _panel_off():
    """``(reason, sentence)`` when an enabled panel would not open, else None. Never raises."""
    try:
        reason = session_shell_install.panel_gap()
    except Exception:  # a display observation never blocks an install
        return None
    if reason is None:
        return None
    words = _ui_text("session_shell.panel_off_" + reason, declared=True)
    return reason, words or f"panel off ({reason})"


def _panel_off_line():
    off = _panel_off()
    return "session shell: " + off[1] if off else None


def _ui_text(key, **values):
    """One catalog line in the person's declared language (`tools/i18n/messages.json`)."""
    catalog = str(Path(__file__).resolve().parents[1] / "i18n")
    if catalog not in sys.path:
        sys.path.insert(0, catalog)
    import ui_text
    return ui_text.translator()(key, **values)


def _personal_setup(*, verify=False):
    """The person's own check of this device, run once: ``(result, lines)``. Only shown, never a
    reason for the command that asked to end differently."""
    try:
        result = personal_setup.check()
        return result, personal_setup.lines(result, verify=verify)
    except (Exception, KeyboardInterrupt) as exc:
        return {"status": "failed", "detail": repr(exc)}, [f"personal setup check: not shown ({exc!r})"]


def _session_shell_notices(result):
    lines = []
    for skipped in result.get("profile", {}).get("skipped_login", ()):
        reason = _ui_text("session_shell.login_skip_" + skipped["reason"])
        line = _ui_text("session_shell.login_skipped", path=repr(skipped["path"]), reason=reason)
        if skipped["block_may_remain"]:
            line += " " + _ui_text("session_shell.login_block_may_remain")
        lines.append(line)
    return lines


def _ensure_session_shell(lines, *, dry_run=False, default_enabled=False, timeout=None):
    try:
        result = session_shell_install.ensure(
            dry_run=dry_run, default_enabled=default_enabled, timeout=timeout)
        lines.append("session shell: " + result["status"])
        notices = _session_shell_notices(result)
        lines.extend(notices)
        return notices
    except (OSError, ValueError, subprocess.SubprocessError, safe_fs.SafetyError,
            codex_launcher.CodexLauncherError) as exc:
        lines.append("session shell: native fallback (" + str(exc) + ")")
        return []


def _ensure_design_tools(lines, *, deadline=None):
    """Prepare the design tools' packages and browser; the one line that says what is still
    missing, else None. Never a reason for the command that asked to end differently."""
    try:
        gap = design_tools_install.ensure(deadline=deadline)
        line = design_tools_install.line(gap) if gap else None
    except Exception as exc:  # noqa: BLE001 -- the next update tries again
        line = f"design tools: not prepared ({exc})"
    if line:
        lines.append(line)
    return line


def cmd_install(args):
    first_install = _new_global_install(args.scope)
    runtimes = resolve_runtimes(args)
    lines = [f"install: runtime={r} scope={args.scope} plugin={args.plugin} dry_run={args.dry_run}" for r in runtimes]
    checks = []
    results = []
    bootstrap_failed = False

    for rt in runtimes:
        driver = get_driver(rt)
        result = driver.install(scope=args.scope, plugin=args.plugin, dry_run=args.dry_run)
        results.append(result)

        for a in result["actions"]:
            dest = a.get("dest", "")
            detail = a.get("detail")
            line = f"{rt}: {a['action']} {dest} -> {a['status']}"
            if detail and a["status"] not in ("created", "unchanged"):
                line += f" ({detail})"
            lines.append(line)

            check_name = Path(dest).name if dest else "x"
            checks.append(
                {
                    "id": f"{rt}.{a['action']}.{check_name}",
                    "ok": a["status"] != "blocked",
                    "detail": detail if detail else a["status"],
                }
            )

    any_blocked = any(result["blocked"] for result in results)

    if not any_blocked:
        routing = _ensure_routing(runtimes, dry_run=args.dry_run)
        lines.append(
            "routing-config: " + routing["status"] + " " + routing["path"]
            + " enabled=" + ",".join(routing["enabled"])
        )
        checks.append(
            {
                "id": "routing-config.user-policy",
                "ok": True,
                "detail": routing["status"],
            }
        )
        # A preserved file is never rewritten (DP-23), so install is the one
        # moment to say out loud when it has drifted from the shipped policy.
        if routing["status"] == "preserved":
            routing_state = routing_config.validate()
            if routing_state.get("status") == "drift":
                lines.append("routing-config: drift — " + routing_state["detail"])
        try:
            bundle_config = report_bundle_config.ensure(
                args.report_bundle_root, dry_run=args.dry_run
            )
        except ValueError as exc:
            any_blocked = True
            lines.append(f"report-bundle-config: blocked ({exc})")
            checks.append({"id": "report-bundle-config.root", "ok": False, "detail": str(exc)})
        else:
            lines.append(
                "report-bundle-config: " + bundle_config["status"] + " "
                + bundle_config["path"] + " root=" + bundle_config["root"]
            )
            checks.append({
                "id": "report-bundle-config.root",
                "ok": True,
                "detail": bundle_config["status"],
            })
        inventory = compute_hosts_config.ensure(dry_run=args.dry_run)
        fleet_preferences = fleet_config.ensure(dry_run=args.dry_run)
        lines.append("fleet-config: " + fleet_preferences["status"] + " " + fleet_preferences["path"])
        lines.append("compute-hosts-config: " + inventory["status"] + " " + inventory["path"])
        checks.append({
            "id": "compute-hosts-config.inventory",
            "ok": True,
            "detail": inventory["status"],
        })
        if args.dry_run:
            launcher_results = bootstrap.install_launchers(dry_run=True)
            history_key = _ensure_herdr_history_key(launcher_results, dry_run=True)
            lines.append(f"herdr history key: {history_key['status']}")
            lines.append("bootstrap: mem-import skipped (dry-run — no dry-run mode for restore_memory)")
            for lr in launcher_results:
                lines.append(f"bootstrap: launcher {lr['name']} -> {lr['status']} (dry-run)")
                checks.append(
                    {
                        "id": f"bootstrap.launcher.{lr['name']}",
                        "ok": lr["status"] != "skipped-collision",
                        "detail": lr.get("detail", lr["status"]),
                    }
                )
            bootstrap_failed = any(
                lr["status"] == "skipped-collision" for lr in launcher_results
            )
        else:
            mem_result = bootstrap.restore_memory()
            lines.append(f"bootstrap: mem-import -> {mem_result['action']} ({mem_result['detail']})")
            checks.append(
                {
                    "id": "bootstrap.mem-import",
                    "ok": mem_result["action"] != "failed",
                    "detail": mem_result["detail"],
                }
            )
            bootstrap_failed = mem_result["action"] == "failed"

            launcher_results = bootstrap.install_launchers(dry_run=False)
            history_key = _ensure_herdr_history_key(launcher_results)
            lines.append(f"herdr history key: {history_key['status']}")
            for lr in launcher_results:
                lines.append(f"bootstrap: launcher {lr['name']} -> {lr['status']}")
                checks.append(
                    {
                        "id": f"bootstrap.launcher.{lr['name']}",
                        "ok": lr["status"] != "skipped-collision",
                        "detail": lr.get("detail", lr["status"]),
                    }
                )
            bootstrap_failed = bootstrap_failed or any(
                lr["status"] == "skipped-collision" for lr in launcher_results
            )

    # A blocked install never seeds the new-install default; existing choices refresh as before.
    # Node first: the panel's assets are built with it.
    environment = [node_runtime.ensure_node(dry_run=args.dry_run)]
    _ensure_session_shell(lines, dry_run=args.dry_run, default_enabled=first_install and not any_blocked)
    if not args.dry_run:
        _ensure_design_tools(lines)
    environment.extend(host_probes.run())
    for probe in environment:
        lines.append(f"environment: {probe['id']} -> {probe['status']} ({probe['detail']})")

    user_config_rows = [] if args.dry_run else user_config.status()
    if user_config_rows:
        lines.append("user config (edit any time; `harness config status` repeats this):")
        lines.extend("  " + line for line in user_config.lines(user_config_rows))

    exit_code = EXIT_BLOCKED if any_blocked else EXIT_FAIL if bootstrap_failed else EXIT_OK
    # Only a first install picks by sign-in; an older one keeps every runtime it already used.
    if first_install and not any_blocked and routing["status"] == "created":
        try:
            lines.extend(harness_connect.first(
                runtimes, {*installed_runtimes("global"), *runtimes},
                hang_key=_hang_herdr_history_key if first_install else None, color=_color(args))["lines"])
        except Exception as exc:  # noqa: BLE001 -- never a reason for an install to fail
            lines.append(f"harness connection: unchanged ({exc})")
    if exit_code == EXIT_OK:
        entrance = _ui_text("install.entrance")
        if entrance:
            lines.append(entrance)
    panel = None if args.dry_run else _panel_off_line()
    if panel:
        lines.append(panel)
    return {"runtime": runtimes, "channel": "plugin" if args.plugin else "dev", "checks": checks,
            "drift": [], "exit": exit_code, "lines": lines, "environment": environment,
            "user_config": user_config_rows}


def cmd_verify(args):
    runtimes = resolve_runtimes(args, installed_only=True)
    all_checks = []
    ok = True
    for rt in runtimes:
        activation_state = paths.harness_state_dir(rt, args.scope) / "activation.json"
        if activation_state.exists() or activation_state.is_symlink():
            try:
                report = runtime_activation.doctor(rt, strict=True, scope=args.scope)
                status = report["status"]
                rt_checks = [
                    {
                        "id": f"{rt}.runtime-activation",
                        "ok": report["ok"],
                        "detail": (
                            f"freshness={report['freshness']} "
                            f"next={report['next_action']}"
                        ),
                    }
                ]
            except (runtime_activation.ActivationError, OSError, ValueError) as exc:
                rt_checks = [
                    {
                        "id": f"{rt}.runtime-activation",
                        "ok": False,
                        "detail": f"activation state invalid: {exc}",
                    }
                ]
        else:
            driver = get_driver(rt)
            rt_checks = verifier.run(rt, driver)
        all_checks.extend(rt_checks)
        if any(not c["ok"] for c in rt_checks):
            ok = False
    routing = routing_config.validate()
    all_checks.append({
        "id": "routing-config.user-policy",
        "ok": routing["ok"],
        "detail": routing["status"] + ": " + routing["path"] + (
            " — " + routing["detail"] if routing["status"] == "drift" else ""
        ),
    })
    if not routing["ok"]:
        ok = False
    bundle_config = report_bundle_config.validate()
    all_checks.append({
        "id": "report-bundle-config.root",
        "ok": bundle_config["ok"],
        "detail": bundle_config["status"] + ": " + bundle_config["path"],
    })
    if not bundle_config["ok"]:
        ok = False
    for surface_id, check_id in (("compute-hosts", "compute-hosts-config.inventory"),
                                 ("fleet", "fleet-config.language"),
                                 ("memory-sync", "memory-sync-config.policy")):
        row = user_config.status([surface_id])[0]
        all_checks.append({
            "id": check_id,
            "ok": row["ok"],
            "detail": row["reading"] + ": " + row["path"],
        })
        if not row["ok"]:
            ok = False
    pyyaml = host_probes.probe_pyyaml()
    all_checks.append({"id": pyyaml["id"], "ok": pyyaml["status"] == "ok", "detail": pyyaml["detail"]})
    if pyyaml["status"] != "ok":
        ok = False
    launcher = bootstrap.compute_hosts_status()
    launcher_expected = bootstrap.compute_hosts_expected()
    launcher_skipped = launcher["status"] == "missing" and not launcher_expected
    launcher_ok = launcher["status"] == "healthy" or launcher_skipped
    launcher_detail = launcher["status"] + ": " + launcher["target"]
    if launcher_skipped:
        launcher_detail = (
            "SKIP: common PATH launchers were not installed by this "
            "runtime-activation-only channel"
        )
    all_checks.append({
        "id": "bootstrap.launcher.compute-hosts",
        "ok": launcher_ok,
        "detail": launcher_detail,
    })
    if launcher["status"] == "healthy":
        try:
            smoke = subprocess.run(
                [launcher["target"], "--help"],
                capture_output=True, text=True, timeout=10,
                env={**os.environ, "COMPUTE_HOSTS_CONFIG": str(Path(os.devnull))},
            )
            smoke_ok = smoke.returncode == 0
            smoke_detail = "forwarding smoke passed" if smoke_ok else (smoke.stderr or "smoke failed").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            smoke_ok, smoke_detail = False, str(exc)
        all_checks.append({"id": "bootstrap.launcher.compute-hosts-smoke", "ok": smoke_ok, "detail": smoke_detail})
        ok = ok and smoke_ok
    elif not launcher_skipped:
        ok = False
    panel = _panel_off() if args.scope == "global" else None
    if panel:
        all_checks.append({"id": "session-shell.panel", "ok": False, "detail": panel[1]})
        ok = False
    try:
        gap = design_tools_install.gap() if args.scope == "global" else None
    except Exception:  # noqa: BLE001 -- an observation only
        gap = None
    if gap:  # a warning: nothing else depends on the design tools
        all_checks.append({"id": "design-tools", "ok": True, "warning": True,
                           "detail": design_tools_install.line(gap)})
    watches = verifier.inotify_warning()
    if watches:
        all_checks.append(watches)
    lines = [("⚠" if c.get("warning") else "✓" if c["ok"] else "✗") + f" {c['id']} {c['detail']}"
             for c in all_checks]
    result = {"runtime": runtimes, "channel": "plugin" if args.plugin else "dev", "checks": all_checks,
              "drift": [], "exit": EXIT_OK if ok else EXIT_VERIFY_FAIL, "lines": lines}
    setup, said = _personal_setup(verify=True)
    if said:
        lines.extend(said)
        result["personal_setup"] = setup
    return result


def _is_current_release(root):
    """This very program belongs to ``root`` (an update leaves the older one running to its end)."""
    return bool(root) and Path(root).resolve() == design_tools_install.ROOT


def cmd_update(args):
    try:
        managed = distribution.is_managed()
    except distribution.DistributionError as exc:
        return {
            "runtime": args.runtimes or [],
            "channel": "managed-release",
            "checks": [{"id": "update.state", "ok": False, "detail": str(exc)}],
            "drift": [],
            "exit": EXIT_FAIL,
            "lines": [f"update: invalid managed release state: {exc}"],
        }
    if managed:
        incompatible = []
        if args.dry_run:
            incompatible.append("--dry-run")
        if args.scope != "global":
            incompatible.append(f"--scope {args.scope}")
        if args.plugin:
            incompatible.append("--plugin")
        if incompatible:
            detail = "unsupported for managed releases: " + ", ".join(incompatible)
            return {
                "runtime": args.runtimes or [],
                "channel": "managed-release",
                "checks": [{"id": "update.options", "ok": False, "detail": detail}],
                "drift": [],
                "exit": EXIT_BLOCKED,
                "lines": [f"update: blocked: {detail}"],
            }
        if args.reapply:
            return {
                "runtime": args.runtimes or [],
                "channel": "managed-release",
                "checks": [
                    {
                        "id": "update.mode",
                        "ok": False,
                        "detail": "--reapply is for checkout copy-once drift, not managed releases",
                    }
                ],
                "drift": [],
                "exit": EXIT_BLOCKED,
                "lines": [
                    "update: blocked: --reapply is unavailable for managed releases"
                ],
            }
        try:
            result = distribution.update(
                version=args.version,
                runtimes=args.runtimes,
                automatic=args.auto,
                force_prune_unproven=getattr(args, "force_prune_unproven", False),
            )
        except distribution.DistributionError as exc:
            return {
                "runtime": args.runtimes or [],
                "channel": "managed-release",
                "checks": [{"id": "update.release", "ok": False, "detail": str(exc)}],
                "drift": [],
                "exit": EXIT_FAIL,
                "lines": [f"update: managed release failed: {exc}"],
            }
        lines = [
            f"update: managed release {result['status']} version={result['version']}"
        ]
        lines.extend(
            line for line in result.get("report_lines", []) if isinstance(line, str)
        )
        for item in result.get("preserved", []):
            if not isinstance(item, dict) or not item.get("path"):
                continue
            line = f"preserved user-changed: {item['path']}"
            if line not in lines:
                lines.append(line)
        for runtime in result.get("runtimes", []):
            action = result.get("session_action", {}).get(runtime)
            lines.append(f"updated: {runtime} session_action={action}")
        refresh = result.get("timer_refresh") or {}
        if refresh.get("kind") == "launch-agent" and refresh.get("status") == "configured-manual":
            # launchd holds no daily job until it is registered again; say it once here.
            detail = next((line.strip() for line in str(refresh.get("detail") or "").splitlines()
                           if line.strip()), "launchctl failed")
            lines.append(f"auto-update: the daily check could not be registered again ({detail[:200]}); "
                         "next: run hearting auto-update enable")
        if not result.get("runtimes") and _is_current_release(result.get("release_root")):
            _ensure_design_tools(lines)  # no activation ran, so an unfinished preparation goes on here
        panel = _panel_off_line()
        if panel:  # said once, at the end (an activation's notice carries it too)
            lines = [line for line in lines if not line.endswith(panel)] + [panel]
        checks = [{"id": "update.release", "ok": True,
                   "detail": f"{result['status']} {result['version']}"}]
        skipped_hints = {}
        release_root = result.get("release_root", "<release-root>")
        for runtime, reason in result.get("skipped", {}).items():
            template = UPDATE_SKIP_HINTS.get(reason)
            if template is None:
                lines.append(f"skipped: {runtime} ({reason})")
                continue
            hint = template.format(runtime=runtime, release_root=release_root)
            lines.append(f"skipped: {runtime} ({reason}) — {hint}")
            skipped_hints[runtime] = hint
            checks.append({"id": f"update.skipped.{runtime}", "ok": False,
                           "detail": f"{reason}: {hint}"})
        payload = {
            "runtime": result.get("runtimes", []),
            "channel": "managed-release",
            "release": result,
            "checks": checks,
            "drift": [],
            "exit": EXIT_OK,
            "lines": lines,
        }
        if skipped_hints:
            payload["skipped_hints"] = skipped_hints
        return payload

    runtimes = resolve_runtimes(args)
    drift = manifest.check_drift(runtimes, scope=args.scope)
    lines = [f"update: runtime={r} reapply={args.reapply}" for r in runtimes]
    checks = []

    if not args.reapply:
        if drift:
            for d in drift:
                lines.append(f"drift: {d['runtime']}/{d['path']} ({d['detail']})")
            checks.append(
                {
                    "id": "update.drift",
                    "ok": False,
                    "detail": f"found {len(drift)} drift item(s); use --reapply or inspect manually",
                }
            )
            exit_code = EXIT_DRIFT
        else:
            checks.append({"id": "update.drift", "ok": True, "detail": "no drift"})
            exit_code = EXIT_OK
        launcher_results = bootstrap.install_launchers(dry_run=args.dry_run)
        history_key = _ensure_herdr_history_key(launcher_results, dry_run=args.dry_run)
        lines.append(f"herdr history key: {history_key['status']}")
        for launcher in launcher_results:
            if launcher["name"] != "compute-hosts":
                continue
            status = launcher["status"]
            lines.append(f"bootstrap: launcher compute-hosts -> {status}" +
                         (f" ({launcher['detail']})" if launcher.get("detail") else ""))
            launcher_ok = status != "skipped-collision"
            checks.append({
                "id": "bootstrap.launcher.compute-hosts",
                "ok": launcher_ok,
                "detail": launcher.get("detail", status),
            })
            if not launcher_ok:
                exit_code = EXIT_FAIL
        return {"runtime": runtimes, "channel": "plugin" if args.plugin else "dev", "checks": checks,
                "drift": drift, "exit": exit_code, "lines": lines}

    # --reapply: build sources dict from current projector plan's copy_once entries.
    sources = {rt: {} for rt in runtimes}
    for rt in runtimes:
        entries = projector.plan([rt], scope=args.scope)[rt]
        for entry in entries:
            if entry["action"] == "copy_once":
                relpath = Path(entry["dest"]).name
                sources[rt][relpath] = entry["source"]

    result = manifest.reapply(
        runtimes, scope=args.scope, sources=sources, dry_run=args.dry_run
    )

    for r in result["reapplied"]:
        action = "would reapply" if args.dry_run else "reapplied"
        lines.append(f"{action}: {r['runtime']}/{r['path']}")
    if args.dry_run:
        lines.append(f"would reapply {len(result['reapplied'])} file(s)")
    for c in result["conflicts"]:
        lines.append(f"conflict: {c['runtime']}/{c['path']} ({c.get('status')})")
    for v in result["verify_failed"]:
        lines.append(f"verify_failed: {v['runtime']}/{v['path']} ({v.get('status')})")
    for m in result["missing"]:
        lines.append(f"missing: {m['runtime']}/{m['path']}")

    checks.append({"id": "update.reapplied", "ok": True, "detail": f"reapplied {len(result['reapplied'])} file(s)"})
    checks.append(
        {
            "id": "update.conflicts",
            "ok": not result["conflicts"],
            "detail": f"{len(result['conflicts'])} conflict(s)",
        }
    )
    checks.append(
        {
            "id": "update.verify_failed",
            "ok": not result["verify_failed"],
            "detail": f"{len(result['verify_failed'])} verification failure(s)",
        }
    )
    checks.append({"id": "update.missing", "ok": True, "detail": f"{len(result['missing'])} missing file(s)"})

    exit_code = EXIT_DRIFT if (result["conflicts"] or result["verify_failed"]) else EXIT_OK
    return {"runtime": runtimes, "channel": "plugin" if args.plugin else "dev", "checks": checks,
            "drift": drift, "exit": exit_code, "lines": lines}


def cmd_status(args):
    runtimes = resolve_runtimes(args)
    lines = []
    checks = []
    managed = None
    if args.scope == "global" and not args.plugin:
        try:
            managed = distribution.managed_status()
        except distribution.DistributionError as exc:
            return {
                "runtime": runtimes,
                "channel": "managed-release",
                "checks": [
                    {"id": "distribution.status", "ok": False, "detail": str(exc)}
                ],
                "drift": [],
                "exit": EXIT_FAIL,
                "lines": [f"managed release: invalid state: {exc}"],
            }
    observed = []
    for rt in runtimes:
        try:
            activation = runtime_activation.status(rt, scope=args.scope)
            freshness = activation.get("freshness", "unknown")
            if activation.get("mode") is None:
                freshness = "not-activated"
        except runtime_activation.ActivationError as exc:
            activation = None
            freshness = f"error:{exc}"
        managed_runtime = False
        if managed and activation and rt in managed["runtimes"]:
            source = activation.get("source_root")
            try:
                managed_runtime = (
                    activation.get("mode") == "packaged"
                    and source is not None
                    and Path(source).expanduser().resolve(strict=False)
                    == Path(managed["release_root"]).expanduser().resolve(strict=False)
                )
            except (OSError, TypeError, ValueError):
                managed_runtime = False
        if managed_runtime:
            channel = "managed-release"
            version = managed["version"]
            drift_count = 0
        else:
            status = get_driver(rt).status(scope=args.scope)
            channel = status["channel"]
            version = status["version"]
            drift_count = status["drift_count"]
        detail = (
            f"channel={channel} version={version} drift={drift_count} "
            f"projection={freshness}"
        )
        healthy = freshness in ("fresh", "not-activated")
        checks.append({"id": f"{rt}.status", "ok": healthy, "detail": detail})
        lines.append(f"{rt}: {detail}")
        # A runtime with neither an activation nor a copy install has no
        # version to disagree with the installed ones.
        if freshness == "not-activated" and version == "not-installed":
            continue
        observed.append({"runtime": rt, "version": version,
                         "source_root": (activation or {}).get("source_root")})
    versions = sorted({row["version"] for row in observed if row["version"]})
    skew = None
    if len(versions) > 1:
        detail = "; ".join(f"{row['runtime']}={row['version']} "
                           f"({row['source_root'] or 'unknown'})" for row in observed)
        lines.append(f"version-skew: runtimes disagree — {detail}")
        lines.append("next: harness update --version latest, "
                     "then harness runtime refresh --runtime all")
        checks.append({"id": "runtime.version-skew", "ok": False, "detail": detail})
        skew = {"versions": versions, "runtimes": observed}
    failure = managed.get("auto_update_failure") if managed else None
    if failure:
        line = (f"auto-update: last scheduled update failed at {failure['at'][:19]}Z "
                f"({failure['reason']}: {failure['detail']})")
        # On a Mac, an older plist keeps every scheduled run past the bound until a run by hand moves it.
        if failure["reason"] == "activation-timeout" and distribution.scheduler_kind() == "launch-agent":
            line += "; next: run hearting update once by hand"
        lines.append(line)
    channel = managed["channel"] if managed else ("plugin" if args.plugin else "dev")
    result = {
        "runtime": runtimes,
        "channel": channel,
        "checks": checks,
        "drift": [],
        "exit": EXIT_OK,
        "lines": lines,
    }
    if args.scope == "global" and not args.plugin:
        try:
            client = session_shell_install._client()
            waiting = []
            for binding in client.bindings():
                if binding.get("harness") not in runtimes:
                    continue
                reason = client.upgrade_wait_reason(binding)
                if reason:
                    waiting.append({"harness": binding["harness"], "sid": binding["sid"], "reason": reason})
            if waiting:
                from fleet.config import ui_text
                for item in waiting:
                    label = ui_text("session_shell.upgrade_reason_" + item["reason"].replace("-", "_"))
                    lines.append(f"session shell: {item['harness']} {item['sid'][:8]} · {label}")
                result["session_shell_waiting"] = waiting
        except (OSError, ValueError, TypeError, KeyError, ImportError, AttributeError, RuntimeError):
            pass  # A display observation never changes installation health.
    if skew:
        result["version_skew"] = skew
    if managed:
        result["release"] = managed
    return result


def cmd_uninstall(args):
    runtimes = resolve_runtimes(args)
    lines = []
    checks = []
    preserved = []

    def preserve(runtime, path):
        item = {"runtime": runtime, "path": str(path)}
        if not any(existing["path"] == item["path"] for existing in preserved):
            preserved.append(item)
            lines.append(f"preserved user-changed: {path}")

    try:
        for runtime in runtimes:
            runtime_activation.validate_scope(runtime, args.scope)
    except runtime_activation.ActivationError as exc:
        return {
            "runtime": runtimes,
            "channel": "dev",
            "checks": [{"id": "uninstall.preflight", "ok": False, "detail": f"invalid-before-mutation: {exc}"}],
            "drift": [],
            "exit": EXIT_BLOCKED,
            "lines": [f"uninstall: blocked before mutation: {exc}"],
        }

    for rt in runtimes:
        launcher_snapshot = None
        if rt == "codex" and not args.dry_run:
            launcher_snapshot = codex_launcher.capture_snapshot(
                operation="uninstall"
            )
        try:
            if rt == "codex":
                try:
                    launcher_result = codex_launcher.uninstall(
                        dry_run=args.dry_run,
                        transaction_snapshot=launcher_snapshot,
                    )
                    lines.append(
                        "uninstall: codex — managed launcher "
                        + launcher_result["status"]
                    )
                    checks.append(
                        {
                            "id": "codex.managed-launcher",
                            "ok": True,
                            "detail": launcher_result["status"],
                        }
                    )
                except codex_launcher.CodexLauncherError as exc:
                    lines.append(f"uninstall: codex — managed launcher blocked: {exc}")
                    checks.append(
                        {"id": "codex.managed-launcher", "ok": False, "detail": str(exc)}
                    )
                    if launcher_snapshot is not None:
                        if "postimages" not in launcher_snapshot:
                            codex_launcher.seal_snapshot(launcher_snapshot)
                        codex_launcher.restore_snapshot(launcher_snapshot)
                    return {
                        "runtime": runtimes,
                        "channel": "dev",
                        "checks": checks,
                        "drift": [],
                        "exit": EXIT_BLOCKED,
                        "lines": lines,
                    }
                if (
                    not args.dry_run
                    and os.environ.get("HARNESS_INSTALLER_FAIL_AFTER_UNINSTALL_LAUNCHER") == "1"
                ):
                    # Private-fixture fault injection only: proves a failure
                    # immediately after the managed launcher's uninstall commit
                    # boundary — before any remaining uninstall step for this
                    # runtime runs — restores the launcher to its exact
                    # pre-uninstall bytes/state instead of leaving a partial
                    # uninstall with the protected ingress already removed.
                    raise RuntimeError(
                        "injected failure after uninstall launcher commit boundary"
                    )
            try:
                deactivated = runtime_activation.deactivate(
                    rt, scope=args.scope, dry_run=args.dry_run
                )
            except runtime_activation.ActivationError as exc:
                deactivated = None
                lines.append(f"uninstall: {rt} — projection deactivation blocked: {exc}")
                checks.append({"id": f"{rt}.deactivate", "ok": False, "detail": str(exc)})
            if deactivated is not None:
                for path in deactivated.get("preserved", []):
                    preserve(rt, path)
            if deactivated is not None and deactivated["status"] != "not-active":
                verb = "would remove" if args.dry_run else "removed"
                lines.append(
                    f"uninstall: {rt} — projection {deactivated['status']}; "
                    f"{verb} {len(deactivated['removed'])} owned path(s)"
                )
                checks.append(
                    {
                        "id": f"{rt}.deactivate",
                        "ok": True,
                        "detail": f"{deactivated['status']}: {len(deactivated['removed'])} path(s)",
                    }
                )

            manifest_path = manifest._manifest_path(rt, args.scope)
            manifest_data, loaded_manifest_state = manifest.load_ownership_manifest(
                manifest_path, rt, args.scope
            )

            if manifest_data is None:
                lines.append(f"uninstall: {rt} — no manifest; nothing to remove")
                checks.append({"id": f"{rt}.uninstall", "ok": True, "detail": "no manifest, nothing to uninstall"})
                if launcher_snapshot is not None:
                    codex_launcher.discard_snapshot(launcher_snapshot)
                continue

            runtime_home = paths.runtime_home(rt, args.scope)

            copy_once_dests = [runtime_home / relpath for relpath in manifest_data.get("files", {})]

            entries = projector.plan([rt], scope=args.scope)[rt]
            symlink_entries = [e for e in entries if e["action"] == "symlink"]
            symlink_dests = [Path(e["dest"]) for e in symlink_entries]

            if args.dry_run:
                would_remove_copy_once = 0
                would_remove_symlinks = 0
                for d in copy_once_dests:
                    relpath = str(d.relative_to(runtime_home))
                    current = safe_fs.capture_state(d)
                    if current.kind == "missing":
                        continue
                    if current.kind != "file" or current.digest != manifest_data["files"][relpath]:
                        preserve(rt, d)
                    else:
                        would_remove_copy_once += 1
                        lines.append(f"uninstall(dry-run): {rt} — remove copy-once file {d}")
                for d in symlink_dests:
                    entry = next(e for e in symlink_entries if Path(e["dest"]) == d)
                    current = safe_fs.capture_state(d)
                    if current.kind == "missing":
                        continue
                    raw_target = Path(os.readlink(d)) if current.kind == "symlink" else None
                    resolved = (
                        raw_target if raw_target is None or raw_target.is_absolute()
                        else d.parent / raw_target
                    )
                    if current.kind != "symlink" or resolved.resolve(strict=False) != Path(entry["source"]).resolve(strict=False):
                        preserve(rt, d)
                    else:
                        would_remove_symlinks += 1
                        lines.append(f"uninstall(dry-run): {rt} — remove symlink {d}")
                lines.append(f"uninstall(dry-run): {rt} — remove manifest {manifest_path}")
                checks.append(
                    {
                        "id": f"{rt}.uninstall",
                        "ok": True,
                        "detail": (
                            f"dry-run: would remove {would_remove_copy_once} copy-once file(s) "
                            f"and {would_remove_symlinks} symlink(s); preserved "
                            f"{sum(1 for item in preserved if item['runtime'] == rt)} "
                            "user-changed path(s)"
                        ),
                    }
                )
                continue

            deletion_targets = [*symlink_dests, *copy_once_dests, manifest_path]
            with safe_fs.TargetLocks(deletion_targets):
                symlink_states = []
                for entry in symlink_entries:
                    d = Path(entry["dest"])
                    current = safe_fs.capture_state(d)
                    if current.kind == "missing":
                        continue
                    if current.kind != "symlink":
                        preserve(rt, d)
                        continue
                    raw_target = Path(os.readlink(d))
                    resolved = (
                        raw_target if raw_target.is_absolute() else d.parent / raw_target
                    ).resolve(strict=False)
                    expected_target = Path(entry["source"]).resolve(strict=False)
                    if resolved != expected_target:
                        preserve(rt, d)
                        continue
                    symlink_states.append((d, current))

                copy_states = []
                for relpath, d in zip(
                    manifest_data.get("files", {}), copy_once_dests
                ):
                    manifest._safe_relpath(relpath)
                    current = safe_fs.capture_state(d)
                    if current.kind == "missing":
                        continue
                    expected_hash = manifest_data["files"][relpath]
                    if current.kind != "file" or current.digest != expected_hash:
                        preserve(rt, d)
                        continue
                    copy_states.append((relpath, d, current))

                manifest_state = safe_fs.capture_state(manifest_path)
                if manifest_state != loaded_manifest_state:
                    raise RuntimeError(
                        f"expected-state-mismatch: manifest changed while preparing uninstall: {manifest_path}"
                    )
                if manifest_state.kind not in {"file", "missing"}:
                    raise RuntimeError(
                        f"ownership-unproved: manifest path has unsafe kind: {manifest_path}"
                    )

                # 1) Remove only exact, still-owned symlink projections.
                for d, current in symlink_states:
                    auth = safe_fs.authority(
                        d,
                        owner=f"installer-manifest:{rt}:symlink",
                        allowed_paths=(d,),
                        expected=current,
                    )
                    safe_fs.remove_exact(auth)
                    lines.append(f"uninstall: {rt} — removed symlink {d}")

                # 2) Back up and remove byte-exact copy-once files.
                for relpath, d, current in copy_states:
                    backup_path = (
                        paths.harness_state_dir(rt, args.scope)
                        / "local-patches"
                        / relpath
                    )
                    manifest._atomic_write_bytes(backup_path, d.read_bytes())
                    auth = safe_fs.authority(
                        d,
                        owner=f"installer-manifest:{rt}:copy-once:{relpath}",
                        allowed_paths=(d,),
                        expected=current,
                    )
                    safe_fs.remove_exact(auth)
                    lines.append(
                        f"uninstall: {rt} — removed copy-once file {d} "
                        f"(backed up to {backup_path})"
                    )

                # 3) Remove the exact manifest object last.
                if manifest_state.kind == "file":
                    auth = safe_fs.authority(
                        manifest_path,
                        owner=f"installer-manifest:{rt}:registry",
                        allowed_paths=(manifest_path,),
                        expected=manifest_state,
                    )
                    safe_fs.remove_exact(auth)
                    lines.append(f"uninstall: {rt} — removed manifest {manifest_path}")

            checks.append(
                {
                    "id": f"{rt}.uninstall",
                    "ok": True,
                    "detail": (
                        f"removed {len(copy_states)} copy-once file(s) and "
                        f"{len(symlink_states)} symlink(s); preserved "
                        f"{sum(1 for item in preserved if item['runtime'] == rt)} "
                        "user-changed path(s)"
                    ),
                }
            )
        except Exception as exc:
            if launcher_snapshot is not None:
                if "postimages" not in launcher_snapshot:
                    codex_launcher.seal_snapshot(launcher_snapshot)
                codex_launcher.restore_snapshot(launcher_snapshot)
            lines.append(
                f"uninstall: {rt} — blocked after managed-launcher commit; "
                f"launcher restored to its exact pre-uninstall state: {exc}"
            )
            checks.append({"id": f"{rt}.uninstall", "ok": False, "detail": str(exc)})
            return {
                "runtime": runtimes,
                "channel": "dev",
                "checks": checks,
                "drift": [],
                "exit": EXIT_BLOCKED,
                "lines": lines,
                "preserved": preserved,
            }
        if launcher_snapshot is not None:
            codex_launcher.discard_snapshot(launcher_snapshot)

    full = (
        args.scope == "global"
        and (
            getattr(args, "target", None) == "all"
            or "all" in (args.runtimes or [])
            or set(runtimes) == set(RUNTIMES)
        )
    )
    if full and args.scope == "global":
        history_restore = herdr_integration.restore_history_key(dry_run=args.dry_run)
        lines.append("uninstall: herdr history key — " + history_restore["status"])
        autostart = herdr_integration.set_autostart(False, dry_run=args.dry_run)
        lines.append("uninstall: herdr autostart — " + _autostart_text(autostart))
        fleet_launchers = bootstrap.uninstall_fleet_launchers(dry_run=args.dry_run)
        for fleet_launcher in fleet_launchers:
            status = fleet_launcher["status"]
            lines.append(f"uninstall: common {fleet_launcher['name']} launcher — {status}")
            checks.append({
                "id": f"bootstrap.launcher.{fleet_launcher['name']}",
                "ok": True,
                "detail": status,
            })
        launcher_result = bootstrap.uninstall_compute_hosts(dry_run=args.dry_run)
        lines.append("uninstall: common compute-hosts launcher — " + launcher_result["status"])
        checks.append({
            "id": "bootstrap.launcher.compute-hosts",
            "ok": launcher_result["status"] != "preserved-foreign",
            "detail": launcher_result["status"],
        })
    else:
        lines.append("uninstall: herdr history key — retained for other runtimes")
        lines.append("uninstall: common Fleet launchers — retained for other runtimes")
        lines.append("uninstall: common compute-hosts launcher — retained for other runtimes")
        checks.append({
            "id": "bootstrap.launcher.compute-hosts",
            "ok": True,
            "detail": "retained for partial runtime uninstall",
        })
        return {"runtime": runtimes, "channel": "dev", "checks": checks, "drift": [], "exit": EXIT_OK, "lines": lines, "preserved": preserved}
    return {
        "runtime": runtimes,
        "channel": "dev",
        "checks": checks,
        "drift": [],
        "exit": EXIT_OK,
        "lines": lines,
        "preserved": preserved,
    }


# Commands that read an existing activation: for them ``all`` names the
# activated runtimes, so a runtime never activated here is not refused or
# reported missing. ``activate`` keeps every runtime.
_ACTIVATED_RUNTIME_COMMANDS = {"status", "doctor", "refresh"}


def _runtime_targets(value, command=None, scope="global"):
    values = value if isinstance(value, list) else [value]
    if not values or "all" in values:
        if command in _ACTIVATED_RUNTIME_COMMANDS:
            activated = installed_runtimes(scope, activated_only=True)
            if activated:
                return [runtime for runtime in runtime_activation.RUNTIMES
                        if runtime in activated or runtime in values]
        return list(runtime_activation.RUNTIMES)
    result = []
    for runtime in values:
        if runtime not in result:
            result.append(runtime)
    return result


def _runtime_emit_shape(command, reports, exit_code, lines):
    if len(reports) == 1:
        result = dict(reports[0])
        result.update({"command": command, "exit": exit_code, "lines": lines})
        return result
    return {
        "command": command,
        "runtimes": reports,
        "exit": exit_code,
        "lines": lines,
    }


def cmd_runtime(args):
    # A release activation runs under its caller's 300-second limit.
    started = time.monotonic()
    first_install = args.runtime_command == "activate" and _new_global_install(args.scope)
    targets = _runtime_targets(args.runtime, args.runtime_command, args.scope)
    reports = []
    lines = []
    exit_code = EXIT_OK
    snapshots = []
    snapshots_by_runtime = {}
    launcher_snapshot = None
    runtime_activation.MODEL_FOLLOW_LINES.clear()

    try:
        # Validate the complete multi-runtime request before any snapshot,
        # lock-file creation, directory creation, or state write.
        for runtime in targets:
            runtime_activation.validate_request(
                runtime,
                args.runtime_command,
                mode=args.mode if args.runtime_command == "activate" else None,
                source=args.source if args.runtime_command == "activate" else None,
                scope=args.scope,
            )
        if args.runtime_command in {"activate", "refresh"}:
            source = args.source if args.runtime_command == "activate" else None
            if "codex" in targets:
                launcher_snapshot = codex_launcher.capture_snapshot(
                    operation="uninstall"
                )
            for runtime in targets:
                snapshot = runtime_activation.capture_runtime_state(
                    runtime, source, args.scope
                )
                snapshots.append(snapshot)
                snapshots_by_runtime[runtime] = snapshot
        for runtime in targets:
            if args.runtime_command == "status":
                report = runtime_activation.status(runtime, args.scope)
                if report["freshness"] in {
                    "missing", "cache-stale", "duplicate", "unsupported"
                }:
                    exit_code = EXIT_VERIFY_FAIL
            elif args.runtime_command == "activate":
                report = runtime_activation.activate(
                    runtime,
                    args.mode,
                    args.source,
                    args.scope,
                    transaction_snapshot=snapshots_by_runtime[runtime],
                )
            elif args.runtime_command == "refresh":
                report = runtime_activation.refresh(
                    runtime, args.scope,
                    transaction_snapshot=snapshots_by_runtime[runtime],
                )
            elif args.runtime_command == "doctor":
                report = runtime_activation.doctor(runtime, args.strict, args.scope)
                if not report["ok"]:
                    exit_code = EXIT_VERIFY_FAIL
            else:
                raise runtime_activation.ActivationError(
                    f"unknown runtime command: {args.runtime_command}"
                )
            if args.runtime_command in {"activate", "refresh"}:
                runtime_activation.seal_runtime_state(
                    snapshots_by_runtime[runtime]
                )
            if runtime == "codex" and args.runtime_command in {"status", "doctor"}:
                launcher_report = codex_launcher.status()
                report["managed_launcher"] = launcher_report
                if args.runtime_command == "doctor" and launcher_report.get("installed"):
                    report["ok"] = False
                    exit_code = EXIT_VERIFY_FAIL
                    report["next_action"] = "harness runtime refresh --runtime codex to retire the managed launcher"
            reports.append(report)
            for message in report.get("report_lines", []):
                lines.append(f"{runtime}: {message}")
            freshness = report.get("freshness")
            if freshness is None and isinstance(report.get("status"), dict):
                freshness = report["status"].get("freshness")
            lines.append(
                f"{runtime}: {args.runtime_command} "
                f"freshness={freshness} "
                f"next={report.get('next_action', 'none')}"
            )
            for state_path in report.get("bundle_runtime_state", []):
                lines.append(
                    f"{runtime}: bundle-runtime-state {state_path} "
                    "(runtime state inside the immutable release bundle; "
                    "remove it, nothing may write there)"
                )
        if args.runtime_command == "doctor":
            # The README sends a new install here. PyYAML is a stated requirement that only
            # the planning (frame) step reads, so say once when it is missing; direct work
            # runs without it, so the exit code stays as it is.
            pyyaml = host_probes.probe_pyyaml()
            if pyyaml["status"] != "ok":
                lines.append("missing: " + pyyaml["detail"])
            # Cross-surface skew is a property of the INSTALLATION, not of any one runtime,
            # so it is reported once after the per-runtime loop. The managed release root
            # is passed in rather than imported inside runtime_activation, which keeps that
            # module free of the distribution/network layer.
            skew = runtime_activation.surface_skew(
                distribution.current_path(), scope=args.scope
            )
            for surface in skew["surfaces"]:
                lines.append(
                    "surface %s: %s label=%s root=%s" % (
                        surface["name"],
                        "present" if surface["present"] else "absent",
                        surface["label"] or "-",
                        surface["root"] or "-",
                    )
                )
            if skew["ok"]:
                lines.append(
                    "surface-skew: none compared=" + ",".join(skew["compared"])
                )
            else:
                for entry in skew["skewed"]:
                    lines.append(
                        "surface-skew: %s differs across %s" % (
                            entry["subtree"],
                            " | ".join("+".join(group) for group in entry["groups"]),
                        )
                    )
                lines.append(
                    "next: harness update --version latest (release) and "
                    "harness runtime refresh --runtime all (runtimes)"
                )
                exit_code = EXIT_VERIFY_FAIL
            for report in reports:
                report["surface_skew"] = skew
            if shutil.which("herdr") is None:
                # Optional, never a failure: one line names what is off without herdr.
                lines.append("optional: " + host_probes.probe_herdr()["detail"])
        if args.runtime_command in {"activate", "refresh"} and "codex" in targets:
            try:
                launcher_result = codex_launcher.uninstall(
                    transaction_snapshot=launcher_snapshot
                )
            except codex_launcher.CodexUnavailableError as exc:
                launcher_result = {
                    "action": "managed-launcher",
                    "status": "already-retired",
                    "target": str(codex_launcher.wrapper_path(codex_launcher.default_bin_dir())),
                    "detail": str(exc),
                }
                if launcher_snapshot is not None:
                    codex_launcher.seal_snapshot(launcher_snapshot)
            except codex_launcher.CodexLauncherError as exc:
                raise runtime_activation.ActivationError(
                    f"Codex managed launcher installation failed: {exc}"
                ) from exc
            if os.environ.get("HARNESS_INSTALLER_FAIL_AFTER_LAUNCHER") == "1":
                # Private-fixture fault injection only: proves rollback restores
                # both the just-committed launcher transaction and every runtime
                # snapshot when a failure lands immediately after the launcher
                # commit boundary, the narrowest possible post-commit window.
                raise runtime_activation.ActivationError(
                    "injected failure after launcher commit boundary"
                )
            lines.append(
                "codex: managed-launcher "
                f"status={launcher_result['status']} target={launcher_result.get('target', '-') }"
            )
            for report in reports:
                if report.get("runtime") == "codex":
                    report["managed_launcher"] = launcher_result
        if args.runtime_command in {"activate", "refresh"}:
            shared_launchers = bootstrap.install_launchers(dry_run=True)
            history_key = _ensure_herdr_history_key(shared_launchers)
            lines.append(f"herdr history key: {history_key['status']}")
            routing = _ensure_routing(targets)
            lines.append(
                "routing-config: " + routing["status"] + " " + routing["path"]
                + " enabled=" + ",".join(routing["enabled"])
            )
            for report in reports:
                report["routing_config"] = routing
            requested_root = (
                args.report_bundle_root if args.runtime_command == "activate" else None
            )
            bundle_config = report_bundle_config.ensure(requested_root)
            lines.append(
                "report-bundle-config: " + bundle_config["status"] + " "
                + bundle_config["path"] + " root=" + bundle_config["root"]
            )
            for report in reports:
                report["report_bundle_config"] = bundle_config
            fleet_preferences = fleet_config.ensure()
            lines.append("fleet-config: " + fleet_preferences["status"] + " " + fleet_preferences["path"])
            for report in reports:
                report["fleet_config"] = fleet_preferences
            inventory = compute_hosts_config.ensure()
            lines.append("compute-hosts-config: " + inventory["status"] + " " + inventory["path"])
            for report in reports:
                report["compute_hosts_config"] = inventory
            # What each activation did to the model table (it runs before the agent definitions
            # are drawn); the same line from two runtimes is said once.
            lines.extend(dict.fromkeys(
                line for report in reports for line in report.get("model_follow_lines", [])))
    except Exception as exc:
        rollback_errors = []
        for snapshot in reversed(snapshots):
            try:
                if not snapshot.get("_sealed"):
                    runtime_activation.seal_runtime_state(snapshot)
                runtime_activation.restore_runtime_state(snapshot)
            except Exception as rollback_exc:
                rollback_errors.append(str(rollback_exc))
        if launcher_snapshot is not None:
            try:
                if "postimages" not in launcher_snapshot:
                    codex_launcher.seal_snapshot(launcher_snapshot)
                codex_launcher.restore_snapshot(launcher_snapshot)
            except Exception as rollback_exc:
                rollback_errors.append(f"launcher: {rollback_exc}")
        for report in reports:
            report["rolled_back"] = True
        if snapshots:
            lines.append("runtime invocation rollback encountered changed targets" if rollback_errors
                         else "runtime invocation rolled back across all selected runtimes")
        if rollback_errors:
            lines.append("rollback errors: " + "; ".join(rollback_errors))
        # A table the activation already edited stays edited (its `.bak` is beside it): say so.
        lines.extend(line for line in runtime_activation.MODEL_FOLLOW_LINES if line not in lines)
        lines.append(f"runtime {args.runtime_command}: blocked: {exc}")
        for snapshot in snapshots:
            runtime_activation.discard_runtime_state(snapshot)
        if launcher_snapshot is not None:
            codex_launcher.discard_snapshot(launcher_snapshot)
        if not isinstance(exc, runtime_activation.ActivationError) and not rollback_errors:
            raise
        return _runtime_emit_shape(
            args.runtime_command,
            reports + [{"error": str(exc)}],
            EXIT_BLOCKED,
            lines,
        )

    for snapshot in snapshots:
        runtime_activation.discard_runtime_state(snapshot)
    if launcher_snapshot is not None:
        codex_launcher.discard_snapshot(launcher_snapshot)

    if args.runtime_command in {"activate", "refresh"}:
        activated_roots = {report.get("active_root") for report in reports
                           if report.get("active_root")}
        for active_root in activated_roots:
            runtime_activation.reconnect_peer_obligations(active_root)
            runtime_activation.reconnect_resource_observers(active_root)
            distribution.reconnect_cached_displays(active_root)
        # A first install has no memory store, and mem refuses to create one at a
        # derived path: create it here, after the activation committed. Best
        # effort, so it can neither fail nor roll back the activation; importing
        # a dump stays with `install`.
        try:
            mem_result = bootstrap.restore_memory(import_dump=False)
        except Exception as exc:
            mem_result = {"action": "failed", "detail": str(exc)}
        lines.append(f"bootstrap: mem-store -> {mem_result['action']} ({mem_result['detail']})")
        # Node first: the panel's assets are built with it.
        node = node_runtime.ensure_node(deadline=started + 150)
        node_line = f"environment: {node['id']} -> {node['status']} ({node['detail']})"
        lines.append(node_line)
        shell_notices = _ensure_session_shell(lines, default_enabled=first_install,
                                             timeout=max(30, started + 270 - time.monotonic()))
        # One update activates once and may then refresh each runtime: only the first prepares these.
        design = _ensure_design_tools(lines, deadline=started + 270) if args.runtime_command == "activate" else None
        panel = _panel_off_line()
        if panel:
            lines.append(panel)
        # A release's installer and updater print only an activation's notices.
        said = [*([node_line] if node["status"] != "ok" else []), *shell_notices, *([design] if design else []),
                *([panel] if panel else [])]
        if said and reports:
            reports[0]["notices"] = [*reports[0].get("notices", []), *said]

    return _runtime_emit_shape(args.runtime_command, reports, exit_code, lines)


def cmd_extension(args):
    operation = args.extension_command
    try:
        if operation == "inspect":
            report = extensions.inspect_source(args.source)
            blocked = report["status"] == "blocked"
            return {
                "operation": operation,
                "extension": report,
                "checks": report["findings"],
                "drift": [],
                "exit": EXIT_VERIFY_FAIL if blocked else EXIT_OK,
                "lines": [
                    f"extension inspect: {report['status']}: {report['canonical_id']}",
                    f"checksum: {report['source_checksum']}",
                    (
                        "parity: "
                        + ", ".join(
                            f"{runtime}={value['status']}"
                            for runtime, value in report["parity"].items()
                        )
                    ),
                    (
                        "inactive: "
                        + (",".join(report["inactive_surfaces"]) or "none")
                    ),
                    f"findings: {len(report['findings'])}",
                    (
                        f"next: extension add {report['source']}"
                        if not blocked
                        else "next: resolve blocking findings and inspect again"
                    ),
                ],
            }
        if operation == "add":
            result = extensions.add(args.source, args.extension_runtimes)
        elif operation == "update":
            result = extensions.update(args.canonical_id, args.source)
        elif operation == "remove":
            result = extensions.remove(args.canonical_id)
        else:
            raise extensions.ExtensionError(
                "unsupported-operation", f"unsupported extension operation: {operation}"
            )
        changed = "changed" if result["changed"] else "unchanged"
        return {
            "operation": operation,
            "extension": result,
            "checks": [],
            "drift": [],
            "exit": EXIT_OK,
            "lines": [
                f"extension {operation}: {changed}: {result['canonical_id']}",
                f"checksum: {result['snapshot_key']}",
                (
                    "projection: "
                    + ", ".join(
                        f"{runtime}={destination}"
                        for runtime, destination in result["runtime_projection"].items()
                    )
                ),
                f"inactive: {','.join(result['inactive_surfaces']) or 'none'}",
                f"snapshot: {result['snapshot'] or 'removed'}",
                (
                    "next-session: "
                    + ", ".join(
                        f"{runtime}={action}"
                        for runtime, action in result["next_session_action"].items()
                    )
                ),
            ],
        }
    except extensions.ExtensionError as exc:
        exit_code = EXIT_VERIFY_FAIL if operation == "inspect" else EXIT_BLOCKED
        return {
            "operation": operation,
            "extension": None,
            "checks": [{"id": exc.reason, "ok": False, "detail": str(exc)}],
            "drift": [],
            "exit": exit_code,
            "reason": exc.reason,
            "lines": [f"extension {operation}: blocked ({exc.reason}): {exc}"],
        }


def cmd_auto_update(args):
    try:
        result = distribution.auto_update(args.operation)
    except distribution.DistributionError as exc:
        return {
            "operation": args.operation,
            "scheduler": None,
            "checks": [{"id": "auto-update", "ok": False, "detail": str(exc)}],
            "drift": [],
            "exit": EXIT_FAIL,
            "lines": [f"auto-update {args.operation}: failed: {exc}"],
        }
    detail = result["status"]
    lines = [f"auto-update {args.operation}: {result['status']} ({result['kind']})"]
    if args.operation == "status":
        detail = f"{detail} ({result['kind']}) health={result['health']}"
        scheduler = result["scheduler"]
        display_state = {True: "yes", False: "no", None: "unknown"}
        lines.extend([
            f"managed release: version={result.get('version') or '-'} channel={result.get('channel') or '-'}",
            f"scheduler health: {result['health']} ({scheduler.get('detail') or scheduler['probe']})",
            "scheduler state: "
            f"loaded={display_state.get(scheduler.get('loaded'), 'unknown')} "
            f"active={display_state.get(scheduler.get('active'), 'unknown')} "
            f"enabled={display_state.get(scheduler.get('enabled'), 'unknown')}",
        ])
        if scheduler.get("last_trigger") is not None:
            lines.append(f"last trigger: {scheduler['last_trigger']}")
        if scheduler.get("last_result") is not None:
            exit_status = scheduler.get("exit_status")
            exit_detail = f" (exit={exit_status})" if exit_status is not None else ""
            lines.append(f"last result: {scheduler['last_result']}{exit_detail}")
    return {
        "operation": args.operation,
        "scheduler": result,
        "checks": [{"id": "auto-update", "ok": True, "detail": detail}],
        "drift": [],
        "exit": EXIT_OK,
        "lines": lines,
    }


def _color(args) -> bool:
    return not getattr(args, "json", False) and sys.stdout.isatty() and "NO_COLOR" not in os.environ


def connect_harness(name, *, color=False):
    """`hearting connect <name>`; the panel's settings window saves a connection through it too."""
    def activate(runtime):
        return cmd_runtime(build_parser().parse_args(
            ["runtime", "activate", "--runtime", runtime, "--mode", "packaged"]))

    return harness_connect.connect(name, installed_runtimes("global"), activate, color=color)


def cmd_connect(args):
    files = installed_runtimes("global")
    if args.server and args.harness != "cairn":
        build_parser().error("--server goes with `connect cairn`")
    if args.first:
        return harness_connect.first(args.first, files, hang_key=_hang_herdr_history_key, color=_color(args))
    if args.harness is None:
        return harness_connect.status(files, color=_color(args))
    if args.harness == "herdr":
        return harness_connect.connect_herdr(_hang_herdr_history_key, color=_color(args))
    if args.harness == "cairn":
        return harness_connect.connect_cairn(server=args.server, color=_color(args))
    return connect_harness(args.harness, color=_color(args))


def cmd_disconnect(args):
    if args.harness == "herdr":
        return harness_connect.disconnect_herdr(color=_color(args))
    if args.harness == "cairn":
        return harness_connect.disconnect_cairn(color=_color(args))
    return harness_connect.disconnect(args.harness, color=_color(args))


def cmd_config(args):
    """Read-only view of the user-owned configuration registry."""
    rows = user_config.with_model_follow(user_config.status())
    ok = all(row["ok"] for row in rows)
    return {
        "operation": f"config {args.config_command}",
        "user_config": rows,
        "checks": [],
        "drift": [],
        "exit": EXIT_OK if ok else EXIT_VERIFY_FAIL,
        "lines": user_config.lines(rows, verbose=args.verbose),
    }


def cmd_memory(args):
    """Record the shared exchange policy, then join this store to it."""
    operation = args.memory_command
    if operation == "status":
        report = memory_sync_config.validate()
        return {
            "operation": f"memory {operation}",
            "memory_sync": report,
            "checks": [],
            "drift": [],
            "exit": EXIT_OK if report["status"] in {"ok", "absent"} else EXIT_VERIFY_FAIL,
            "lines": [f"memory sync config: {report['status']}: {report['path']}"]
                     + ([f"remote: {report.get('remote_url')}",
                         f"ref: {report.get('ref')}",
                         f"exchange: {report.get('exchange_dir') or '(default)'}"]
                        if report["status"] == "ok" else []),
        }

    try:
        written = memory_sync_config.write(
            remote_url=args.remote_url, ref=args.ref,
            exchange_dir=args.exchange_dir, dry_run=args.dry_run)
    except ValueError as exc:
        return {"operation": f"memory {operation}", "checks": [], "drift": [],
                "exit": EXIT_FAIL, "lines": [f"memory join: invalid policy: {exc}"]}

    lines = [f"memory join: policy {written['status']}: {written['path']}",
             f"remote: {written['remote_url']}",
             f"ref: {written['ref']}",
             f"exchange: {written.get('exchange_dir') or '(default)'}"]
    if args.dry_run:
        lines.append("next: rerun without --dry-run to join")
        return {"operation": f"memory {operation}", "memory_sync": written,
                "checks": [], "drift": [], "exit": EXIT_OK, "lines": lines}

    # `mem` owns every store mutation; this command only supplies the policy.
    mem = paths.agent_home() / "tools" / "memory" / "mem.py"
    completed = subprocess.run(
        [sys.executable, str(mem), "migration", "join", "--apply", "--sync", "--json"],
        text=True, capture_output=True)
    payload = {}
    if completed.stdout.strip():
        try:
            payload = json.loads(completed.stdout.strip().splitlines()[-1])
        except json.JSONDecodeError:
            payload = {}
    ok = completed.returncode == 0 and payload.get("status") != "hard-failure"
    reason = payload.get("sync_reason")
    lines.append(
        f"join: {payload.get('migration_state', 'failed')}"
        f" ({payload.get('reason', completed.stderr.strip()[:120] or 'no output')})")
    if ok:
        lines.append(f"sync exit: {payload.get('sync_exit_code', 'n/a')}" + (f" ({reason})" if reason else ""))
    if ok and payload.get("received") is False:
        # This store is ready, but the join was asked for the shared memory, and that did not come.
        ok = False
        lines.append(_ui_text("memory_join.unreached" if reason == "remote-unavailable" else "memory_join.unfinished",
                              remote=written["remote_url"], reason=reason))
    # Joining is how a new device becomes one of the person's own, so what it lacks is said here.
    setup, said = _personal_setup()
    lines.extend(said)
    return {"operation": f"memory {operation}", "memory_sync": written,
            "join": payload, "personal_setup": setup, "checks": [], "drift": [],
            "exit": EXIT_OK if ok else EXIT_FAIL, "lines": lines}


def _dispatch_contract_module():
    """Best-effort dynamic import of utilities/dispatch_contract.py — the same
    resolver chain `routing_config._dispatch_contract_module` and the peer ledger
    use. Import failure is a caller concern (typed error), never raised here."""
    utilities_dir = Path(__file__).resolve().parents[2] / "utilities"
    if str(utilities_dir) not in sys.path:
        sys.path.insert(0, str(utilities_dir))
    import dispatch_contract
    return dispatch_contract


def _resolve_session_identity(args):
    """This session's harness and id (`utilities/session_identity`), or an explicit
    `--session-id --harness`; none resolvable → a typed error, nothing written."""
    if args.session_id:
        if not args.harness:
            return None, None, "--session-id requires --harness"
        return args.harness, args.session_id, None
    _dispatch_contract_module()  # puts utilities/ on sys.path
    from session_identity import identity
    found = identity()
    if found.known and found.session_id:
        return found.harness, found.session_id, None
    return None, None, ("no session id resolvable "
                         f"({found.confidence}: run inside a harness session, or pass --session-id --harness)")


def cmd_session(args):
    """F-99c — `harness session name <name>`. Writes only `{name, set_at}` to the
    hearting-owned `<dispatch state root>/session-names/<harness>/<session_id>.json`;
    never a runtime record (`~/.claude/sessions/*.json` etc. stay untouched)."""
    operation = f"session {args.session_command}"
    if args.session_command == "shell":
        try:
            if args.action == "status":
                enabled, reason = session_shell_install._client().policy()
                result = {"status": "enabled" if enabled else reason, "changed": False}
            else:
                result = session_shell_install.set_enabled(args.action == "enable", dry_run=args.dry_run)
            line = "session shell: " + result["status"]
            off = _panel_off() if args.action == "status" else None
            if off:
                result["panel"] = off[0]
                line = "session shell: " + off[1]
            lines = [line, *_session_shell_notices(result)]
            if result["status"] == "enabled" and not (off or args.dry_run):
                streams = (sys.stdout, sys.stdin, sys.stderr) if args.json else (sys.stdout,)
                if any(stream is not None and not stream.closed and stream.isatty() for stream in streams):
                    native = session_shell_install.native_here()
                    if native:
                        result["native_here"] = native
                        lines.append(_ui_text("session_shell.native_here", agents=", ".join(native)))
            return {"operation": operation, "session_shell": result, "checks": [], "drift": [],
                    "exit": EXIT_OK, "lines": lines}
        except (OSError, ValueError, subprocess.SubprocessError, safe_fs.SafetyError) as exc:
            return {"operation": operation, "checks": [], "drift": [], "exit": EXIT_FAIL,
                    "lines": ["session shell: " + str(exc)]}
    if args.session_command == "autostart":
        result = (herdr_integration.autostart_status() if args.action == "status"
                  else herdr_integration.set_autostart(args.action == "enable", dry_run=args.dry_run))
        return {"operation": operation, "session_autostart": result, "checks": [], "drift": [],
                "exit": EXIT_FAIL if result["status"] in ("failed", "preserved-foreign") else EXIT_OK,
                "lines": ["session autostart: " + _autostart_text(result)]}
    if args.session_command == "recovery":
        return herdr_recovery.run(args)
    if args.session_command == "move":
        herdr_recovery._utilities_path()
        import session_move
        return {"operation": operation, "checks": [], "drift": [], "lines": [],  # it speaks as it goes
                "exit": session_move.move(args.windows, args.to, args.dry_run)}
    harness, session_id, err = _resolve_session_identity(args)
    if err:
        return {"operation": operation, "checks": [], "drift": [],
                "exit": EXIT_FAIL, "lines": [f"session name: {err}"]}
    try:
        dispatch_contract = _dispatch_contract_module()
        agent_home = Path(dispatch_contract.resolve_agent_home())
        state_root = dispatch_contract.resolve_dispatch_state_root(agent_home, environ=os.environ)
    except Exception as exc:
        return {"operation": operation, "checks": [], "drift": [],
                "exit": EXIT_FAIL, "lines": [f"session name: state root unresolved: {exc}"]}
    path = Path(state_root) / "session-names" / harness / f"{session_id}.json"
    payload = {"name": args.name, "set_at": time.time()}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        return {"operation": operation, "checks": [], "drift": [],
                "exit": EXIT_FAIL, "lines": [f"session name: write failed: {exc}"]}
    return {
        "operation": operation,
        "session_name": {"harness": harness, "session_id": session_id, "path": str(path), **payload},
        "checks": [{"id": "session-name", "ok": True, "detail": f"{harness}/{session_id}"}],
        "drift": [],
        "exit": EXIT_OK,
        "lines": [f"session name: {harness}/{session_id} = {args.name!r}"],
    }


COMMANDS = {
    "install": cmd_install,
    "memory": cmd_memory,
    "config": cmd_config,
    "connect": cmd_connect,
    "disconnect": cmd_disconnect,
    "session": cmd_session,
    "verify": cmd_verify,
    "update": cmd_update,
    "status": cmd_status,
    "uninstall": cmd_uninstall,
    "runtime": cmd_runtime,
    "extension": cmd_extension,
    "model": cmd_model,
    "auto-update": cmd_auto_update,
}


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = COMMANDS.get(args.command)
    if handler is None:
        parser.print_usage(sys.stderr)
        return EXIT_USAGE
    result = handler(args)
    return emit(result, args.json)


if __name__ == "__main__":
    sys.exit(main())
