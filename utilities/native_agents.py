#!/usr/bin/env python3
"""One renderer for the Claude, Codex and OpenCode native agent definitions.

Each `adapters/<runtime>/bin/sync-native-agents.py` declares a `Format` (its
spec text, output paths and body renderer) and delegates here. Two callers use
the same planning code:

* `generate` renders the shipped `models.conf` into `adapters/<runtime>/agents/`
  (`tools/generate.py`, `--check`).
* `runtime_plan` renders the `models.conf` that a runtime home actually selects
  (the user's whole-file copy, else the shipped file) and writes nothing. The
  installer runs it as `sync-native-agents.py --runtime-home HOME --json`.

Every agent ends in exactly one state; there is no "active/inactive" flag:

    shipped   rendered bytes equal the shipped file (the installer links it)
    rendered  rendered bytes differ from the shipped file (installer writes it)
    withheld  its model is main-session-only in the selected config: no file
    skipped   the selected config names something this renderer cannot render

An empty result (every agent withheld) is a normal result, not a fallback to
the shipped definitions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import model_config  # noqa: E402
import model_profile  # noqa: E402

SCHEMA = "hearting.native-agents/v1"
LABELS = {"claude": "Claude", "codex": "Codex", "opencode": "OpenCode"}


class RenderError(ValueError):
    """One agent cannot be rendered from the given config."""


@dataclass(frozen=True)
class Format:
    adapter: str                              # "claude" | "codex" | "opencode"
    kernel_names: tuple[str, ...]             # kernel helpers this adapter generates
    static_names: tuple[str, ...]             # hand-written shipped files, never rendered
    shipped_relpath: Callable[[str], str]     # path below adapters/<adapter>/agents
    dest_name: Callable[[str], str]           # file name below <runtime home>/agents
    # (name, profile or None for a kernel helper, config) -> (body, model or None)
    render: Callable[[str, Optional[str], Mapping[str, str]], tuple[str, Optional[str]]]
    collect_glob: Optional[str] = None        # stale-file sweep on write; None keeps strays
    # (selected config, runtime home) -> the config to render for that home; None keeps it.
    # Lets an adapter fit its pins to what that home's runtime can serve (Codex, PG-52).
    runtime_config: Optional[Callable[[Mapping[str, str], Path], Mapping[str, str]]] = None
    # (config fitted to the home) -> the role default a sub-agent spawned with no
    # model of its own gets, or None where this home cannot serve it (PG-13).
    default_subagent: Optional[Callable[[Mapping[str, str]], Optional[dict]]] = None

    @property
    def label(self) -> str:
        return LABELS[self.adapter]

    @property
    def out_dir(self) -> Path:
        return ROOT / "adapters" / self.adapter / "agents"

    @property
    def shipped_conf(self) -> Path:
        return model_config.shipped_path(self.adapter, source_root=ROOT)


@dataclass(frozen=True)
class Agent:
    name: str
    shipped_relpath: str
    dest_name: str
    status: str                               # render | withheld | skipped
    reason: str = ""
    body: str = ""
    model: Optional[str] = None
    reason_code: str = ""


# The portable profile a native sub-agent gets when neither the spawn nor its
# agent definition names a model. Claude realizes it with
# `hooks/subagent-model-default.sh` (CFG_NATIVE_SUBAGENT=light); Codex with
# `[agents] default_subagent_model` where the home's model list carries it.
# OpenCode's built-ins keep the session model: no plugin seam sees the parent's
# model per spawn (PG-13 limit, core/ADAPTATION.md §10).
NATIVE_SUBAGENT_PROFILE = "light"


def native_subagent_default(adapter: str, cfg: Mapping[str, str]) -> Optional[dict]:
    """``{"model", "budget"}`` of the native sub-agent role default, or None.

    None when the selected config cannot resolve the profile or names a
    main-session-only model for it: a sub-agent then keeps the runtime's own
    behavior instead of a model it must not use.
    """
    try:
        resolved = model_profile.resolve_profile_values(adapter, cfg, NATIVE_SUBAGENT_PROFILE)
    except model_profile.ModelProfileError:
        return None
    model = str(resolved.get("model") or "").strip()
    if not model or model_config.restricted_model(
            model, cfg.get("CFG_MAIN_SESSION_ONLY_MODELS", "").split()):
        return None
    return {"model": model, "budget": str(resolved.get("budget") or "")}


def catalog_tokens(cfg: Mapping[str, str]) -> tuple[list[tuple[str, str]], list[str]]:
    """Return (valid (name, profile) entries, problems) for CFG_NATIVE_AGENT_CATALOG."""
    entries: list[tuple[str, str]] = []
    problems: list[str] = []
    for token in cfg.get("CFG_NATIVE_AGENT_CATALOG", "").split():
        if token.count(":") != 1:
            problems.append(f"malformed CFG_NATIVE_AGENT_CATALOG entry: {token!r}")
            continue
        name, profile = token.split(":", 1)
        if profile == "top":
            # A native subagent can never run the main-session-only model
            # (the admission hook refuses it at every spawn), so a catalog
            # entry pinning it would only generate a definition that always
            # fails (top review m4).
            problems.append(f"CFG_NATIVE_AGENT_CATALOG entry {token!r}: top is not a native agent profile")
            continue
        entries.append((name, profile))
    return entries, problems


def parse_catalog(cfg: Mapping[str, str]) -> list[tuple[str, str]]:
    """Strict form for the shipped catalog: any problem, or an empty catalog, is fatal."""
    entries, problems = catalog_tokens(cfg)
    if problems:
        raise SystemExit(problems[0])
    if not entries:
        raise SystemExit("CFG_NATIVE_AGENT_CATALOG is empty or missing")
    return entries


def plan_agents(fmt: Format, cfg: Mapping[str, str]) -> list[Agent]:
    """Render kernel helpers then the catalog from `cfg`; one Agent per name."""
    restricted = model_config.main_session_only_models(cfg)
    entries, problems = catalog_tokens(cfg)
    requests: list[tuple[str, Optional[str]]] = [(name, None) for name in fmt.kernel_names]
    requests.extend(entries)
    agents = [
        Agent(token, "", "", "skipped", f"unrenderable: {token}")
        for token in problems
    ]
    seen: set[str] = set()
    for name, profile in requests:
        if name in seen:
            continue
        seen.add(name)
        relpath = fmt.shipped_relpath(name)
        dest = fmt.dest_name(name)
        try:
            body, model = fmt.render(name, profile, cfg)
        except model_profile.ProfileNotSet as exc:
            agents.append(Agent(name, relpath, dest, "withheld", str(exc), reason_code=exc.reason))
            continue
        except RenderError as exc:
            agents.append(Agent(name, relpath, dest, "skipped", str(exc)))
            continue
        except (KeyError, ValueError) as exc:  # includes ModelProfileError
            agents.append(Agent(name, relpath, dest, "skipped", f"unrenderable: {exc}"))
            continue
        if model is not None and model_config.restricted_model(model, restricted):
            agents.append(Agent(name, relpath, dest, "withheld",
                                f"{model} is main-session-only in the selected models.conf",
                                model=model))
            continue
        agents.append(Agent(name, relpath, dest, "render", body=body, model=model))
    return agents


def _file_sha(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


# `codex --profile <name>` takes only a plain name and then reads
# `$CODEX_HOME/<name>.config.toml` (codex-rs `ProfileV2Name`: non-empty ASCII
# letters, digits, `_`, `-`). Codex 0.163.0 rejects any other name, such as
# `archive.backup`, with exit 2, so such a file is never a selectable profile.
_CODEX_PROFILE_NAME = re.compile(r"[A-Za-z0-9_-]+")
_CODEX_PROFILE_SUFFIX = ".config.toml"


def codex_profile_configs(home: Path) -> list[Path]:
    """The `<name>.config.toml` files of `home` that `codex --profile <name>` selects, sorted."""
    return [
        path for path in sorted(Path(home).glob("*" + _CODEX_PROFILE_SUFFIX))
        if _CODEX_PROFILE_NAME.fullmatch(path.name[: -len(_CODEX_PROFILE_SUFFIX)])
    ]


def _codex_tables(home: Path) -> list[dict]:
    """Every session configuration of a Codex home, each already layered over `config.toml`.

    An unreadable file stays in the list as ``None`` so that a reader treats it as unknown.
    """
    import tomllib

    def load(path: Path):
        try:
            return tomllib.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError, ValueError):
            return None

    top = load(Path(home) / "config.toml")
    if top is None:
        return [None]
    tables = [top]
    profiles = top.get("profiles")
    for table in (profiles.values() if isinstance(profiles, dict) else ()):
        tables.append({**top, **table} if isinstance(table, dict) else None)
    for path in codex_profile_configs(home):
        profile = load(path)
        tables.append({**top, **profile} if isinstance(profile, dict) else None)
    return tables


def codex_model_lists(home: Path) -> list[Optional[Path]]:
    """The model list each session configuration of a Codex home uses, deduplicated.

    Only a `model_catalog_json` file is followed: it replaces Codex's list for that
    session and is used as it is. ``None`` marks a configuration whose list this reader
    cannot confirm: an unreadable file, an invalid value, or no catalog at all. Without a
    catalog Codex uses `models_cache.json` only while its `fetched_at` is within a 300 s
    TTL and its `client_version` and opaque provider/auth `identity` match the running
    client (codex-rs `models-manager`), which no file read at activation can establish,
    so that cache is never taken as the list a session selects from (PG-13).
    """
    home = Path(home)
    lists: list[Optional[Path]] = []
    for table in _codex_tables(home):
        catalog = table.get("model_catalog_json") if table is not None else None
        if isinstance(catalog, str) and catalog:
            path = Path(catalog).expanduser()
            path = path if path.is_absolute() else home / path
        else:
            path = None
        if path not in lists:
            lists.append(path)
    return lists


def _codex_selectable(models: list) -> dict[str, set]:
    """``{slug: efforts}`` of a model list that a Codex spawn accepts whatever the auth.

    Codex 0.163.0 drops a model whose `supported_in_api` is not true from the spawn list
    of an API-key session (`ModelPreset::filter_by_auth`), refuses a model whose
    `multi_agent_version` is `disabled` under multi-agent v2, and refuses a requested
    effort that the model's `supported_reasoning_levels` do not name. Only a model that
    passes all three in every case is kept; a slug listed twice keeps the efforts both
    entries name.
    """
    selectable: dict[str, set] = {}
    for entry in models:
        if not isinstance(entry, dict) or not isinstance(entry.get("slug"), str):
            continue
        levels = entry.get("supported_reasoning_levels")
        efforts = {level.get("effort") for level in (levels if isinstance(levels, list) else ())
                   if isinstance(level, dict) and isinstance(level.get("effort"), str)}
        if entry.get("supported_in_api") is not True or entry.get("multi_agent_version") == "disabled":
            efforts = set()
        slug = entry["slug"]
        selectable[slug] = efforts if slug not in selectable else selectable[slug] & efforts
    return {slug: efforts for slug, efforts in selectable.items() if efforts}


def codex_listed_models(home: Path) -> Optional[dict]:
    """``{slug: [efforts]}`` every session of `home` can spawn with, or None.

    A model and effort count only when each model list a session uses is confirmed
    (`codex_model_lists`) and accepts them there (`_codex_selectable`). None when any
    list is unconfirmed, absent or unreadable: an unconfirmed list is not a list that
    serves the model (PG-13). Codex's bundled list inside the binary is not read here.
    """
    import json

    listed: Optional[dict] = None
    for path in codex_model_lists(home):
        if path is None:
            return None
        try:
            if path.stat().st_size > 16 * 1024 * 1024:
                return None
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        models = document.get("models") if isinstance(document, dict) else None
        if not isinstance(models, list):
            return None
        entries = _codex_selectable(models)
        listed = entries if listed is None else {
            slug: listed[slug] & entries[slug] for slug in listed if slug in entries}
        listed = {slug: efforts for slug, efforts in listed.items() if efforts}
    return None if listed is None else {slug: sorted(efforts) for slug, efforts in listed.items()}


def runtime_plan(fmt: Format, runtime_home: Path) -> dict:
    """Plan the agents `runtime_home` selects. Reads config and shipped files only."""
    cfg, receipt = model_config.resolve_config(fmt.adapter, runtime=runtime_home, source_root=ROOT)
    if receipt.reason == "user-valid-derived-balanced":
        selected, _ = catalog_tokens(cfg)
        shipped, _ = catalog_tokens(model_profile.load_config(fmt.shipped_conf))
        if not any(name == "balanced" for name, _ in selected):
            balanced = next((f"{name}:{profile}" for name, profile in shipped
                             if name == "balanced"), None)
            if balanced is not None:
                cfg = dict(cfg)
                cfg["CFG_NATIVE_AGENT_CATALOG"] = " ".join(
                    [*cfg.get("CFG_NATIVE_AGENT_CATALOG", "").split(), balanced]
                )
    if fmt.runtime_config is not None:
        cfg = fmt.runtime_config(cfg, runtime_home)
    rows = []
    for agent in plan_agents(fmt, cfg):
        row = {
            "name": agent.name,
            "dest_name": agent.dest_name,
            "shipped_relpath": agent.shipped_relpath,
            "status": agent.status,
            "model": agent.model,
            "reason": agent.reason,
        }
        if agent.status == "render":
            shipped = fmt.out_dir / agent.shipped_relpath
            try:
                same = shipped.is_file() and shipped.read_text(encoding="utf-8") == agent.body
            except (OSError, UnicodeDecodeError):
                same = False
            row["status"] = "shipped" if same else "rendered"
            if not same:
                row["content"] = agent.body
        rows.append(row)
    return {
        "schema": SCHEMA,
        "adapter": fmt.adapter,
        "default_subagent": fmt.default_subagent(cfg) if fmt.default_subagent else None,
        "config": {"source": receipt.source, "reason": receipt.reason, "path": receipt.selected_path},
        "static_names": list(fmt.static_names),
        "agents": rows,
    }


def generate(fmt: Format, check: bool) -> int:
    """Render the shipped config into adapters/<adapter>/agents/ (write or --check)."""
    cfg = model_profile.load_config(fmt.shipped_conf)
    parse_catalog(cfg)
    agents = plan_agents(fmt, cfg)
    broken = [a for a in agents if a.status != "render"
              and not (a.status == "withheld" and a.reason_code == "profile-not-set")]
    if broken:
        for agent in broken:
            print(f"{fmt.label} native agent {agent.name}: {agent.status} ({agent.reason})",
                  file=sys.stderr)
        return 1

    out = fmt.out_dir
    expected = {out / a.shipped_relpath: a.body for a in agents if a.status == "render"}
    stale: list[str] = []
    for path, body in expected.items():
        if check:
            if not path.exists() or path.read_text(encoding="utf-8") != body:
                stale.append(str(path.relative_to(ROOT)))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")

    if fmt.collect_glob:
        extras = [p for p in sorted(out.glob(fmt.collect_glob)) if p not in expected] if out.exists() else []
        if check:
            stale.extend(str(p.relative_to(ROOT)) for p in extras)
        else:
            for path in extras:
                path.unlink()
                if path.parent != out:
                    try:
                        path.parent.rmdir()
                    except OSError:
                        pass

    if stale:
        print(f"{fmt.label} native agent projections are stale:", file=sys.stderr)
        for item in stale:
            print(f"  {item}", file=sys.stderr)
        return 1
    if not check:
        print(f"generated {len(expected)} {fmt.label} native agent projections")
    return 0


def main(fmt: Format, argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="verify generated projections")
    parser.add_argument("--runtime-home", help="plan the agents this runtime home selects (needs --json)")
    parser.add_argument("--json", action="store_true", help="print the runtime plan as JSON")
    args = parser.parse_args(argv)
    if bool(args.runtime_home) != args.json:
        parser.error("--runtime-home and --json go together")
    if args.runtime_home:
        try:
            plan = runtime_plan(fmt, Path(args.runtime_home))
        except (model_config.ModelConfigError, OSError) as exc:
            print(f"{fmt.label} native agent plan failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(plan, ensure_ascii=False, sort_keys=True))
        return 0
    return generate(fmt, args.check)
