"""Registry of every user-owned configuration surface the harness reads.

Install, `harness verify`, and `harness config status` all walk this one list,
so a surface that is added here is seeded, checked, and explained in the same
places. Each entry names where the file lives, what happens when it is absent,
and who creates it. Nothing here writes: seeding stays with each module's
``ensure`` so install order and dry-run semantics are unchanged.
"""

from __future__ import annotations

import compute_hosts_config
import fleet_config
import herdr_integration
import memory_sync_config
import paths
import personal_setup
import report_bundle_config
import routing_config
import user_model_config  # noqa: F401  (documents the models.conf owner)
import sys
from pathlib import Path


# status -> (ok, short human reading)
READINGS = {
    "valid": (True, "ok"),
    "ok": (True, "ok"),
    "template": (True, "template — edit before use"),
    "absent": (True, "absent — optional"),
    "missing": (False, "missing — run `harness install`"),
    "invalid": (False, "invalid"),
    "drift": (True, "valid — drift warnings, see detail"),
    "shipped-default": (True, "shipped default in use"),
}


def _models_conf(runtime):
    def validate():
        path = paths.runtime_home(runtime) / "agent-config" / "models.conf"
        if path.is_symlink() or (path.exists() and not path.is_file()):
            return {"status": "invalid", "ok": False, "path": str(path),
                    "detail": "models.conf must be a regular file"}
        if path.is_file():
            return {"status": "valid", "ok": True, "path": str(path), "detail": "user copy"}
        return {"status": "shipped-default", "ok": True, "path": str(path),
                "detail": "adapters/<runtime>/config/models.conf applies until seeded"}
    return validate


def _session_tidy_policy():
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    from session_tidy_policy import validate_user_config
    return validate_user_config()


def _show_config():
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    from page_delivery import validate_user_config
    return validate_user_config()


def _cairn_register_config():
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    from cairn_register import validate_user_config
    return validate_user_config()


def _herdr_history_key():
    path = herdr_integration._history_path()
    return {"status": "valid" if herdr_integration.history_key_available() else "absent",
            "ok": True, "path": str(path),
            "detail": "disconnected by choice; hearting connect herdr" if fleet_config.herdr_disconnected()
            else "optional managed previous-conversation command"}


def _session_shell_policy():
    import session_shell_install
    client = session_shell_install._client()
    enabled, reason = client.policy()
    return {"status": "valid" if reason in ("enabled", "disabled") and client.policy_path().exists()
            else "absent" if reason == "disabled" else "invalid",
            "ok": reason in ("enabled", "disabled"), "path": str(client.policy_path()),
            "detail": "enabled" if enabled else "native CLI"}


SURFACES = (
    {"id": "session-shell", "title": "Optional native session shell",
     "seeded_by": "first global install (default on); hearting session shell enable/disable",
     "when_absent": "older installations keep native CLI; new global installs seed enabled=true",
     "validate": _session_shell_policy},
    {
        "id": "herdr-history-key",
        "title": "Herdr previous-conversation command",
        "seeded_by": "harness install (optional managed shell command)",
        "when_absent": "`hearting run session_history` remains available",
        "validate": _herdr_history_key,
    },
    {
        "id": "fleet",
        "title": "Fleet title language",
        "seeded_by": "harness install (auto language, once)",
        "when_absent": "title uses NOW's operator-language selection",
        "validate": fleet_config.validate,
    },
    {
        "id": "compute-hosts",
        "title": "compute-host inventory",
        "seeded_by": "harness install (commented template, once)",
        "when_absent": "compute-hosts and the Fleet panel report it unconfigured",
        "validate": compute_hosts_config.validate,
    },
    {
        "id": "dispatch-defaults",
        "title": "dispatch routing policy",
        "seeded_by": "harness install (from activated runtimes, once)",
        "when_absent": "shipped profiles/dispatch-defaults.yaml applies",
        "validate": routing_config.validate,
    },
    {
        "id": "report-bundle",
        "title": "report bundle root",
        "seeded_by": "harness install (XDG data home, once)",
        "when_absent": "report-bundle tools refuse to run",
        "validate": report_bundle_config.validate,
    },
    {
        "id": "show",
        "title": "page hand-over (hearting show)",
        "seeded_by": "first `hearting show` records its port; the user adds the optional laptop entry",
        "when_absent": "the first `hearting show` picks a free port from 5501 and records it",
        "validate": _show_config,
    },
    {
        "id": "cairn-register",
        "title": "Cairn registration of handed pages (hearting show)",
        "seeded_by": "user (optional JSON with cli_path and server_root, or on a host without Cairn inbox_path and host, "
                     "or cairn_server, the registered server that has it; \"laptop_copy\": \"keep\" keeps the laptop "
                     "copy beside it; never created by install)",
        "when_absent": "`hearting show` registers nothing on Cairn and copies to the laptop as before",
        "validate": _cairn_register_config,
    },
    {
        "id": "memory-sync",
        "title": "memory exchange policy",
        "seeded_by": "harness memory join --remote-url <git>",
        "when_absent": "memory stays local to this host",
        "validate": memory_sync_config.validate,
    },
    {
        "id": "personal-setup",
        "title": "your own check of this device (memory join, verify)",
        "seeded_by": "user (optional JSON naming one command; never created by install)",
        "when_absent": "`hearting memory join` says there is no check; `hearting verify` says nothing",
        "validate": personal_setup.validate,
    },
    {
        "id": "session-tidy",
        "title": "session-tidy idle policy",
        "seeded_by": "user (optional JSON; never created by install)",
        "when_absent": "the built-in idle policy applies",
        "validate": _session_tidy_policy,
    },
) + tuple(
    {
        "id": f"models-conf.{runtime}",
        "title": f"{runtime} model roles",
        "seeded_by": f"harness install / runtime activate {runtime} (hard link, once)",
        "when_absent": "shipped adapter default applies",
        "validate": _models_conf(runtime),
    }
    for runtime in ("claude", "codex", "opencode")
)


def status(ids=None) -> list[dict]:
    rows = []
    for surface in SURFACES:
        if ids and surface["id"] not in ids:
            continue
        try:
            result = surface["validate"]()
        except Exception as exc:  # a broken checker is itself a finding
            result = {"status": "invalid", "path": "?", "detail": str(exc)}
        state = result.get("status", "invalid")
        ok, reading = READINGS.get(state, (False, state))
        ok = bool(result.get("ok", ok))
        if state == "missing" and ok:
            reading = "missing — optional; `harness install` seeds a template"
        rows.append({
            "id": surface["id"],
            "title": surface["title"],
            "status": state,
            "ok": ok,
            "reading": reading,
            "path": result.get("path", ""),
            "detail": result.get("detail", ""),
            "seeded_by": surface["seeded_by"],
            "when_absent": surface["when_absent"],
        })
    return rows


def with_model_follow(rows) -> list[dict]:
    """Add "newer n · proposal n · followed n · kept n · held n" to each models.conf reading
    (read-only; a count of 0 is not written)."""
    try:
        utilities = str(Path(__file__).resolve().parents[2] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        import model_follow
    except Exception:
        return rows
    for row in rows:
        runtime = row["id"].partition("models-conf.")[2]
        if not runtime or row["status"] != "valid":
            continue
        try:
            result = model_follow.survey_harness(runtime)
            newer, proposal = model_follow.counts(result)
            followed, kept, held = model_follow.state_counts(result)
        except Exception:
            continue
        notes = [f"{name} {count}" for name, count in
                 (("newer", newer), ("proposal", proposal), ("followed", followed),
                  ("kept", kept), ("held", held)) if count]
        if notes:
            row["reading"] += " · " + " · ".join(notes)
    return rows


def lines(rows, *, verbose=False) -> list[str]:
    out = []
    for row in rows:
        mark = "!" if row["status"] == "drift" else ("✓" if row["ok"] else "✗")
        out.append(f"{mark} {row['id']:<20} {row['reading']:<28} {row['path']}")
        if verbose or row["status"] in {"template", "missing", "absent", "invalid", "drift"}:
            if row["detail"]:
                out.append(f"    {row['detail']}")
            if row["status"] in {"missing", "absent", "template"}:
                out.append(f"    seeded by: {row['seeded_by']}")
                out.append(f"    when absent: {row['when_absent']}")
    return out
