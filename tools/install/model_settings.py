"""Explicit, ownership-preserving edits to a runtime's selected model config."""
from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "utilities"))
import model_config
import model_follow_mark
import model_profile
import native_agents
import opencode_runtime
import safe_fs


class ModelSettingsError(ValueError):
    pass


class ModelSettingsUsageError(ModelSettingsError):
    """A user supplied an unknown or malformed command argument."""


# `keep` and `follow` stand where a model goes: they mark the cell (a line-end record)
# and leave its value alone. Bare words only; a model of that name cannot be set.
MARKS = ("keep", "follow")
GENERAL_PURPOSE = "agent/general-purpose"
_AGENT_CATALOG = "CFG_NATIVE_AGENT_CATALOG"


_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_BUDGETS = {
    "claude": {"low", "medium", "high", "xhigh", "max"},
    "codex": {"low", "medium", "high", "xhigh", "max"},
    "opencode": {"low", "medium", "high", "xhigh", "max", "runtime-default"},
}


def _norm(value: str) -> str:
    return re.sub(r"[-_ ]+", "-", value.strip().lower())


def _key_name(value: str) -> str:
    return re.sub(r"[- ]+", "_", value.strip().upper())


def _resolve_target(adapter: str, raw: str, values: dict[str, str], *,
                    source_root: str | Path | None = None) -> dict[str, str]:
    kind, name = "", raw
    if "/" in raw:
        prefix, suffix = raw.split("/", 1)
        if prefix in {"tier", "profile", "role"}:
            kind, name = prefix, suffix
    name_norm = _norm(name)
    if not name_norm:
        raise ModelSettingsUsageError("target name is empty")

    tiers = sorted({m.group(1) for key in values if (m := model_config.TIER_KEY.fullmatch(key))})
    profiles = [key[len("CFG_MODEL_PROFILE_"):].lower().replace("_", "-")
                for key in values if key.startswith("CFG_MODEL_PROFILE_")
                and key != "CFG_MODEL_PROFILE_GRANULARITY"
                and not key.startswith("CFG_MODEL_PROFILE_GRANULARITY_")]
    if "CFG_MODEL_PROFILE_BALANCED" not in values and "balanced" not in profiles:
        profiles.append("balanced")
    if "top" not in profiles:
        profiles.append("top")  # An explicit edit is the only way to opt in.
    role_matches = []
    for key, text in values.items():
        if key.startswith("CFG_ROLES_"):
            for role in text.split("|"):
                if _norm(role) == name_norm:
                    role_matches.append((role.strip(), key.removeprefix("CFG_ROLES_")))

    tier = next((t for t in tiers if _norm(t) == name_norm), None)
    profile = next((p for p in profiles if _norm(p) == name_norm), None)
    if adapter == "opencode" and (kind == "role" or not (kind or tier or profile)):
        # OpenCode declares role families in its existing consumer, rather than
        # CFG_ROLES_* rows. Consult that routing surface without a model call.
        root = (Path(source_root) if source_root is not None else
                model_config.repository_root())
        mapped = subprocess.run(
            [str(root / "adapters/opencode/bin/role-map.sh"), name_norm.replace("-", " ")],
            text=True, capture_output=True, timeout=10)
        if mapped.returncode not in (0, 64):
            raise ModelSettingsError(f"cannot resolve OpenCode role: {mapped.stderr.strip()}")
        routing = dict(line.split("=", 1) for line in mapped.stdout.splitlines() if "=" in line)
        family_tier = {"fast": "MINI", "balanced": "LIGHT",
                       "deep": "DEEP" if "DEEP" in tiers else "BALANCED_DEEP"}
        routed_tier = family_tier.get(routing.get("family")) if mapped.returncode == 0 else None
        # The external family has no editable config tier. Environment overrides
        # remain native inputs of role-map.sh and are never written here.
        role_matches = [(routing["role"], routed_tier)] if routed_tier in tiers else []
    role = role_matches[0] if role_matches else None
    if kind == "tier" and tier:
        pass
    elif kind == "profile" and profile:
        pass
    elif kind == "role" and role:
        tier = role[1]
    elif kind:
        raise ModelSettingsUsageError(f"unknown {kind} target: {name}")
    elif tier:
        kind = "tier"
    elif profile:
        kind = "profile"
    elif role:
        kind, tier = "role", role[1]
    else:
        raise ModelSettingsUsageError(f"unknown target: {raw}")
    if kind == "tier":
        if not tier:
            raise ModelSettingsUsageError(f"unknown tier: {name}")
        return {"kind": kind, "name": tier.lower().replace("_", "-"), "tier": tier}
    if kind == "profile":
        if not profile:
            raise ModelSettingsUsageError(f"unknown profile: {name}")
        return {"kind": kind, "name": profile, "profile": profile}
    if kind == "role":
        if not role:
            raise ModelSettingsUsageError(f"unknown role: {name}")
        return {"kind": kind, "name": role[0], "tier": role[1], "shared": True}
    raise ModelSettingsUsageError(f"invalid target: {raw}")


def _parse_model(adapter: str, requested: str) -> tuple[str, str | None]:
    if not requested or requested != requested.strip() or any(ord(c) < 32 for c in requested):
        raise ModelSettingsUsageError("model must be a non-empty safe identifier")
    if requested.count("@") > 1:
        raise ModelSettingsUsageError("model may contain at most one @budget suffix")
    if "@" in requested:
        model, budget = requested.rsplit("@", 1)
        if budget not in _BUDGETS[adapter]:
            raise ModelSettingsUsageError(f"unsupported {adapter} budget: {budget!r}")
    else:
        model, budget = requested, None
    if not _MODEL.fullmatch(model):
        raise ModelSettingsUsageError("model must use letters, digits, dot, underscore, slash, or hyphen")
    return model, budget


def _profile_budget(adapter: str, budget: str) -> str:
    return budget


def _edit_bytes(raw: bytes, changed: dict[str, str],
                marks: dict[str, dict | None] | None = None) -> bytes:
    """Replace the values in `changed` and the end-of-line record of the keys in `marks`.

    A line in neither is left byte for byte. A changed value is re-quoted; a line whose
    record alone changes keeps its value text exactly. The user's own comment stays; the
    line keeps at most one record (None removes it).
    """
    marks = marks or {}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ModelSettingsError("configuration is not valid UTF-8") from exc
    lines = text.splitlines(keepends=True)
    preferred_newline = "\r\n" if "\r\n" in text else "\n"
    found: set[str] = set()
    for i, line in enumerate(lines):
        match = model_config.ASSIGNMENT.fullmatch(line.rstrip("\r\n").strip())
        if match and (match.group(1) in changed or match.group(1) in marks):
            key = match.group(1)
            # Replace only the assignment value; retain indentation, comment, and newline.
            newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            body = line[:-len(newline)] if newline else line
            value, comment = model_follow_mark.split_comment(match.group(2))
            if key in marks:
                comment = model_follow_mark.with_record(comment, marks[key])
            if key in changed:
                value = model_config._shell_quote(changed[key])
            prefix = body[:body.find(key) + len(key)]
            lines[i] = f"{prefix}={value}{' ' + comment.lstrip() if comment else ''}{newline}"
            found.add(key)
    missing = [key for key in changed if key not in found]
    if missing:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += preferred_newline
        lines.extend(f"{key}={model_config._shell_quote(changed[key])}{preferred_newline}" for key in missing)
    return "".join(lines).encode("utf-8")


def _general_purpose_edit(values: dict[str, str], profile: str) -> tuple[str | None, dict[str, str]]:
    """Change the first effective general-purpose entry, preserving all other catalog tokens."""
    entries, problems = native_agents.catalog_tokens(values)
    if problems:
        raise ModelSettingsError(problems[0])
    old = next((grade for name, grade in entries if name == "general-purpose"), None)
    if old == profile:
        return old, {}
    catalog = values.get(_AGENT_CATALOG, "")
    token = f"general-purpose:{profile}"
    if old is None:
        catalog = f"{catalog} {token}".strip()
    else:
        pattern = r"(?<!\S)" + re.escape(f"general-purpose:{old}") + r"(?!\S)"
        catalog = re.sub(pattern, token, catalog, count=1)
    return old, {_AGENT_CATALOG: catalog}


def _candidate(adapter: str, values: dict[str, str], target: dict[str, str],
               model: str, budget: str | None) -> tuple[dict[str, str], dict[str, str]]:
    changed: dict[str, str] = {}
    suffix = "VARIANT" if adapter == "opencode" else "EFFORT"
    if target["kind"] == "scalar":
        changed[target["key"]] = model
    elif target["kind"] in {"tier", "role"}:
        tier = target["tier"]
        key = f"CFG_TIER_{tier}_MODEL"
        changed[key] = model
        if budget is not None:
            changed[f"CFG_TIER_{tier}_{suffix}"] = budget
    else:
        profile = target["profile"]
        key = f"CFG_MODEL_PROFILE_{_key_name(profile)}"
        if model == model_profile.PROFILE_OFF and budget is None:
            if adapter != "opencode" or profile not in model_profile.OPENCODE_CLEARABLE_PROFILES:
                raise ModelSettingsUsageError("off is available for OpenCode top, deep and balanced-deep profiles")
            return dict(values), {key: model_profile.PROFILE_OFF}
        profile_values = values
        if profile == "balanced" and "CFG_MODEL_PROFILE_BALANCED" not in values:
            profile_values = model_config._derive_balanced_values(adapter, values)
        if profile == "top" and "CFG_MODEL_PROFILE_TOP" not in values:
            try:
                fallback = model_profile.resolve_profile_values(
                    adapter, values, "top" if adapter == "opencode" else "deep")
            except model_profile.ProfileNotSet:
                fallback = {"budget": "runtime-default"}
            except ValueError as exc:
                raise ModelSettingsError(f"cannot resolve fallback for top declaration: {exc}") from exc
            selected_budget = budget if budget is not None else fallback["budget"]
            changed["CFG_MODEL_PROFILE_TOP"] = f"model/{model}:{_profile_budget(adapter, selected_budget)}"
            return dict(values), changed
        try:
            current = model_profile.resolve_profile_values(adapter, profile_values, profile)
        except model_profile.ProfileNotSet:
            current = {"budget": "runtime-default"}
        except ValueError as exc:
            raise ModelSettingsError(f"cannot resolve current {profile} profile: {exc}") from exc
        selected_budget = budget if budget is not None else current["budget"]
        changed[key] = f"model/{model}:{_profile_budget(adapter, selected_budget)}"
    return dict(values), changed


def _check_saved_variant(adapter: str, model: str | None, variant: str | None,
                         explicit_budget: str | None, observation) -> None:
    """Reject only what the OpenCode catalog observation can decide.

    ``None`` observation means the caller did not supply a catalog (V1 or a
    non-opencode harness): the previous contract is unchanged. Only an observed
    unsupported exact combination is rejected; an unobserved model keeps the
    person's choice, as launch placement excludes only confirmed-unsupported pairs.
    """
    if adapter != "opencode" or observation is None:
        return
    variants = observation.get("variants") if isinstance(observation, dict) else None
    observed = variants.get(model) if isinstance(variants, dict) else None
    if opencode_runtime.variant_support(model, variant, observed) == "unsupported":
        raise ModelSettingsUsageError(
            f"Variant unavailable for {model}: {variant} (지원: {', '.join(observed)})")


def _backup(path: Path, payload: bytes, mode: int) -> Path:
    stem = path.with_name(path.name + ".bak")
    for suffix in range(1000):
        candidate = stem if suffix == 0 else stem.with_name(stem.name + f".{suffix}")
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        except FileExistsError:
            continue
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            safe_fs._fsync_parent(candidate)
            return candidate
        except BaseException:
            # destructive-ok: reason=discard an incomplete exclusive backup; boundary=one backup leaf created with O_EXCL by this invocation
            candidate.unlink(missing_ok=True)
            raise
    raise ModelSettingsError(f"could not allocate an exclusive backup beside {path}")


def _check_candidate(adapter: str, candidate: bytes, source_root) -> dict[str, str]:
    """Re-validate the whole candidate file the way a launch would read it; its values."""
    parsed = _parse_bytes(candidate)
    with tempfile.TemporaryDirectory(prefix="hearting-model-selected-") as isolated:
        isolated_path = Path(isolated) / "agent-config" / "models.conf"
        isolated_path.parent.mkdir()
        isolated_path.write_bytes(candidate)
        _resolved, receipt = model_config.resolve_config(
            adapter, runtime=Path(isolated), source_root=source_root)
        if receipt.source != "user" or Path(receipt.selected_path) != isolated_path:
            raise ModelSettingsError(
                f"candidate was not selected as the complete user file: {receipt.reason}")
    declared_profiles = [key[len("CFG_MODEL_PROFILE_"):].lower().replace("_", "-")
                         for key in parsed if key.startswith("CFG_MODEL_PROFILE_")
                         and key != "CFG_MODEL_PROFILE_GRANULARITY"
                         and not key.startswith("CFG_MODEL_PROFILE_GRANULARITY_")]
    for declared_profile in declared_profiles:
        try:
            model_profile.resolve_profile_values(adapter, parsed, declared_profile)
        except model_profile.ProfileNotSet:
            continue
        except ValueError as exc:
            raise ModelSettingsError(
                f"candidate profile {declared_profile} is invalid: {exc}") from exc
    return parsed


def _commit(path: Path, raw: bytes, mode: int, missing: bool, candidate: bytes):
    """Keep the pre-edit bytes as `.bak`, then replace the file if it is still what was read."""
    backup = None
    current = safe_fs.capture_state(path, include_payload=True)
    if missing and current.kind != "missing":
        raise ModelSettingsError(f"user config changed during update; preserving successor: {path}")
    if not missing and (current.kind != "file" or current.payload != raw or current.mode != mode):
        raise ModelSettingsError(f"user config changed during update; preserving successor: {path}")
    if not missing:
        backup = _backup(path, raw, mode)
    auth = safe_fs.authority(path, owner="model-settings:set", allowed_paths=(path,),
                             allow_leaf_symlink=False, expected=current)
    safe_fs.atomic_write_bytes(auth, candidate, mode, expected=current, create_parents=True)
    return backup


def _refresh_opencode_agents(result, runtime_path):
    """Refresh an installed OpenCode projection after releasing the model-table lock."""
    import runtime_activation

    for scope in ("global", "project"):
        if runtime_activation.paths.runtime_home("opencode", scope) != runtime_path:
            continue
        if not runtime_activation._state_path("opencode", scope).is_file():
            continue
        snapshot = None
        try:
            snapshot = runtime_activation.capture_runtime_state("opencode", None, scope)
            runtime_activation.refresh("opencode", scope, transaction_snapshot=snapshot)
            runtime_activation.seal_runtime_state(snapshot)
        except Exception as exc:
            message = f"models.conf was saved at {result['config_path']}, but OpenCode agent refresh failed: {exc}"
            if snapshot is not None:
                try:
                    if not snapshot.get("_sealed"):
                        runtime_activation.seal_runtime_state(snapshot)
                    runtime_activation.restore_runtime_state(snapshot)
                except Exception as rollback_error:
                    message += f" (rollback failed: {rollback_error})"
            raise ModelSettingsError(message) from exc
        finally:
            if snapshot is not None:
                runtime_activation.discard_runtime_state(snapshot)
        result["lines"].append("OpenCode native agent definitions refreshed")
        break
    return result


def set_model(adapter: str, target_name: str, requested: str, *, runtime: str | Path | None = None,
              environ: dict[str, str] | None = None, source_root: str | Path | None = None,
              dry_run: bool = False, variant_observation=None,
              profile_mark: tuple[str, str] | None = None, _locked: bool = False) -> dict[str, object]:
    if adapter not in model_config.ADAPTERS:
        raise ModelSettingsError(f"unknown harness: {adapter!r}")
    context_target = _norm(target_name) == "context-window" and "/" not in target_name
    agent_target = target_name == GENERAL_PURPOSE
    if agent_target:
        if requested not in model_profile.PORTABLE_PROFILES:
            raise ModelSettingsUsageError(
                f"{GENERAL_PURPOSE} takes a native helper profile: " + ", ".join(model_profile.PORTABLE_PROFILES))
        model, explicit_budget = requested, None
    elif context_target:
        try:
            model = model_config.parse_context_window(requested)
        except model_config.ModelConfigError as exc:
            raise ModelSettingsUsageError(str(exc)) from exc
        explicit_budget = None
    else:
        if requested.partition("@")[0] in MARKS:
            if requested not in MARKS:
                raise ModelSettingsUsageError(f"{requested.partition('@')[0]} takes no @budget")
            return _set_mark(adapter, target_name, requested, runtime=runtime, environ=environ,
                             source_root=source_root, dry_run=dry_run)
        model, explicit_budget = _parse_model(adapter, requested)
    runtime_path = model_config.runtime_home(adapter, runtime, environ)
    path = model_config.user_path(adapter, runtime=runtime_path)
    shipped = model_config.shipped_path(adapter, source_root=source_root)
    missing = not path.exists() and not path.is_symlink()
    if missing:
        raw = shipped.read_bytes()
        mode = stat.S_IMODE(shipped.stat().st_mode)
        values = model_config.parse_config(shipped)
        reason = "user-missing; shipped seed"
    else:
        if path.is_symlink() or not path.is_file():
            raise ModelSettingsError(f"user config must be a regular non-symlink file: {path}")
        info = os.lstat(path)
        if info.st_nlink != 1:
            raise ModelSettingsError(f"user config has a hardlink alias: {path}")
        raw = path.read_bytes()
        mode = stat.S_IMODE(info.st_mode)
        try:
            values, receipt = model_config.resolve_config(adapter, runtime=runtime_path,
                                                         source_root=source_root)
        except model_config.ModelConfigError as exc:
            raise ModelSettingsError(f"cannot select user configuration: {exc}") from exc
        if receipt.source != "user":
            raise ModelSettingsError(f"existing user config preserved: {receipt.reason} ({path})")
        # The complete selected values may contain read-time balanced derivation. Keep raw source
        # declarations authoritative for unrelated edits; only a requested missing profile is materialized.
        try:
            values = model_config.parse_config(path, allow_symlink=False)
        except model_config.ModelConfigError as exc:
            raise ModelSettingsError(f"existing user config is malformed: {exc}") from exc
        reason = receipt.reason
    if agent_target:
        target = {"kind": "agent", "name": GENERAL_PURPOSE}
        old_grade, changed = _general_purpose_edit(values, requested)
    else:
        target = ({"kind": "scalar", "name": "context-window",
                   "key": model_config.CONTEXT_WINDOW_KEY} if context_target else
                  _resolve_target(adapter, target_name, values, source_root=source_root))
        if requested == model_profile.PROFILE_OFF and target["kind"] != "profile":
            raise ModelSettingsUsageError("off requires an OpenCode model profile")
        _, changed = _candidate(adapter, values, target, model, explicit_budget)
    marks = {}
    if profile_mark is not None:
        # The popup edits the model and its mark together. Recheck the
        # displayed reference under the same lock as the table replacement.
        source, action = profile_mark
        if target["kind"] != "profile" or requested == model_profile.PROFILE_OFF or action not in MARKS:
            raise ModelSettingsUsageError("automatic updates need a profile model")
        key = f"CFG_MODEL_PROFILE_{_key_name(target['profile'])}"
        ref, sep, _ = values.get(key, "").rpartition(":")
        current = ("profile/" + target["profile"] if ref.startswith("model/") else
                   "tier/" + ref.lower().replace("_", "-"))
        if not sep or source != current:
            raise ModelSettingsError("profile reference changed")
        previous = model_follow_mark.read_marks(raw.decode("utf-8")).get(key)
        marks[key] = _mark_record(previous, action)
    elif target["kind"] == "profile" and requested != model_profile.PROFILE_OFF:
        key = f"CFG_MODEL_PROFILE_{_key_name(target['profile'])}"
        ref, sep, _ = values.get(key, "").rpartition(":")
        if sep and not ref.startswith("model/"):
            tier = f"CFG_TIER_{_key_name(ref)}_MODEL"
            records = model_follow_mark.read_marks(raw.decode("utf-8"))
            if tier in records or key in records:
                marks[key] = _inherited_mark(values[tier], records.get(tier), model)
    candidate = _edit_bytes(raw, changed, marks)
    parsed = _check_candidate(adapter, candidate, source_root)
    if target["kind"] == "scalar":
        try:
            model_config.resolve_context_window(parsed)
        except model_config.ModelConfigError as exc:
            raise ModelSettingsError(f"candidate context window is invalid: {exc}") from exc
    elif agent_target:
        resolved_values = model_config._derive_balanced_values(adapter, parsed) if requested == "balanced" else parsed
        try:
            model_profile.resolve_profile_values(adapter, resolved_values, requested)
        except ValueError as exc:
            raise ModelSettingsError(f"candidate profile is invalid: {exc}") from exc
    elif target["kind"] == "profile":
        new_profile_values = parsed
        if target["profile"] == "balanced":
            new_profile_values = model_config._derive_balanced_values(adapter, parsed)
        try:
            new_profile = model_profile.resolve_profile_values(adapter, new_profile_values, target["profile"])
        except model_profile.ProfileNotSet:
            new_profile = {"model": None, "budget": None}
        except ValueError as exc:
            raise ModelSettingsError(f"candidate profile is invalid: {exc}") from exc
    else:
        tier = target["tier"]
        if not parsed.get(f"CFG_TIER_{tier}_MODEL"):
            raise ModelSettingsError(f"candidate does not declare tier {tier}")
    target_fields: dict[str, object] = {}
    if target["kind"] == "scalar":
        old_context_window = model_config.resolve_context_window(values)[0]
        new_context_window = model_config.resolve_context_window(parsed)[0]
        old_model = old_budget = new_model = new_budget = None
        unchanged = (target["key"] in values and old_context_window == new_context_window)
        target_fields = {
            "requested_context_window": new_context_window,
            "old_context_window": old_context_window,
            "new_context_window": new_context_window,
        }
    elif agent_target:
        old_model = new_model = old_budget = new_budget = None
        unchanged = old_grade == requested
        target_fields = {"old_profile": old_grade, "new_profile": requested}
    else:
        old_profile_values = values
        if target.get("profile") == "balanced" and "CFG_MODEL_PROFILE_BALANCED" not in values:
            old_profile_values = model_config._derive_balanced_values(adapter, values)
        old_profile = None
        if "profile" in target and (target["profile"] != "top" or "CFG_MODEL_PROFILE_TOP" in values):
            try:
                old_profile = model_profile.resolve_profile_values(adapter, old_profile_values, target["profile"])
            except model_profile.ProfileNotSet:
                pass
        old_model = (values.get(f"CFG_TIER_{target['tier']}_MODEL") if "tier" in target else
                     old_profile["model"] if old_profile else None)
        old_budget = (values.get(f"CFG_TIER_{target['tier']}_{'VARIANT' if adapter == 'opencode' else 'EFFORT'}") if "tier" in target else
                      old_profile["budget"] if old_profile else None)
        new_model = parsed.get(f"CFG_TIER_{target['tier']}_MODEL") if "tier" in target else new_profile["model"]
        new_budget = (parsed.get(f"CFG_TIER_{target['tier']}_{'VARIANT' if adapter == 'opencode' else 'EFFORT'}")
                      if "tier" in target else new_profile["budget"])
        unchanged = old_model == new_model and (explicit_budget is None or old_budget == new_budget)
        if requested == model_profile.PROFILE_OFF:
            unchanged = all(values.get(key) == value for key, value in changed.items())
        else:
            _check_saved_variant(adapter, new_model, new_budget, explicit_budget, variant_observation)
    if profile_mark is not None:
        unchanged = candidate == raw
    refresh_agents = adapter == "opencode" and target["kind"] != "scalar" and not dry_run
    display_old = (old_grade or "(not set)") if agent_target else old_model or "(not set)"
    display_new = requested if agent_target else new_model or "(not set)"
    if unchanged:
        projected = None
        if target["kind"] == "scalar" and not dry_run and adapter in {"claude", "codex"}:
            try:
                from native_context import project_context_window
                if adapter == "claude":
                    import runtime_activation
                    projected = project_context_window(
                        adapter, runtime=runtime_path, source_root=source_root,
                        claude_merge=lambda **kwargs: runtime_activation._merge_claude_settings(
                            Path(source_root or model_config.repository_root()), None,
                            "global", config_path=runtime_path / "settings.json", **kwargs),
                        context_only=True)
                else:
                    projected = project_context_window(adapter, runtime=runtime_path,
                                                       source_root=source_root)
            except Exception as exc:
                raise ModelSettingsError(
                    f"models.conf is unchanged at {path}; native context projection failed: {exc}") from exc
        unchanged_value = f"{display_old} -> {display_new}" if agent_target else f"-> {display_new}"
        result = {"operation": "model-set", "status": "unchanged", "exit": 0,
                "runtime": adapter, "config_path": str(path), "target": target,
                "requested_model": requested, "old_model": old_model, "new_model": new_model,
                "old_budget": old_budget, "new_budget": new_budget, "changed_keys": [],
                "backup": None, "source_reason": reason,
                "lines": ([f"model set: unchanged {adapter} context-window -> {new_context_window} tokens",
                           *(projected or {}).get("report_lines", [])]
                          if target["kind"] == "scalar" else
                          [f"model set: unchanged {adapter} {target['name']} {unchanged_value}"]),
                **target_fields}
        return _refresh_opencode_agents(result, runtime_path) if refresh_agents and not _locked else result
    if dry_run:
        if agent_target:
            preview = f"{GENERAL_PURPOSE} {display_old} -> {display_new}"
        elif context_target:
            preview = f"context-window -> {new_context_window} tokens"
        else:
            preview = f"{target['name']} -> {display_new}"
        return {"operation": "model-set", "status": "planned", "exit": 0,
                "runtime": adapter, "config_path": str(path), "target": target,
                "requested_model": requested, "old_model": old_model, "new_model": new_model,
                "old_budget": old_budget, "new_budget": new_budget, "changed_keys": sorted(changed),
                "backup": None, "source_reason": reason,
                "lines": [f"model set: would update {adapter} {preview}"],
                **target_fields}
    if not _locked:
        # Do all authoritative reads again after acquiring the stable canonical lock.
        # Concurrent cooperating edits therefore compose instead of losing keys.
        path.parent.mkdir(parents=True, exist_ok=True)
        with safe_fs.TargetLock(path):
            result = set_model(adapter, target_name, requested, runtime=runtime_path,
                               source_root=source_root, dry_run=False,
                               variant_observation=variant_observation, profile_mark=profile_mark, _locked=True)
        return _refresh_opencode_agents(result, runtime_path) if refresh_agents else result
    backup = _commit(path, raw, mode, missing, candidate)
    projection_lines = []
    if target["kind"] == "scalar" and adapter in {"claude", "codex"}:
        try:
            from native_context import CONTEXT_PREFIX, project_context_window
            if adapter == "claude":
                import runtime_activation
                projected = project_context_window(
                    adapter, runtime=runtime_path, source_root=source_root,
                    claude_merge=lambda **kwargs: runtime_activation._merge_claude_settings(
                        Path(source_root or model_config.repository_root()), None,
                        "global", config_path=runtime_path / "settings.json", **kwargs),
                    context_only=True)
            else:
                projected = project_context_window(adapter, runtime=runtime_path,
                                                   source_root=source_root)
            projection_lines = [line for line in projected.get("report_lines", [])
                                if not line.startswith(CONTEXT_PREFIX)]
            if projected.get("path"):
                projection_lines.append(f"native context: {projected['path']}")
        except Exception as exc:
            raise ModelSettingsError(
                f"models.conf was saved at {path}, but native context projection failed: {exc}") from exc
    # A non-cooperating writer can race the final precheck->rename window; do not roll back a successor.
    if target["kind"] == "scalar":
        lines = [f"model set: {adapter} context-window {old_context_window} -> {new_context_window} tokens",
                 f"config: {path}", f"backup: {backup or 'none (new user config)'}"]
        lines.extend(projection_lines)
    else:
        lines = [f"model set: {adapter} {target['name']} {display_old} -> {display_new}",
                 f"config: {path}", f"backup: {backup or 'none (new user config)'}"]
    if target.get("shared"):
        lines.insert(1, f"shared tier: {target['tier']} (all consumers of this tier follow the change)")
    return {"operation": "model-set", "status": "changed", "exit": 0,
            "runtime": adapter, "config_path": str(path), "target": target,
            "requested_model": requested, "old_model": old_model, "new_model": new_model,
            "old_budget": old_budget, "new_budget": new_budget, "changed_keys": sorted(changed),
            "backup": str(backup) if backup else None, "source_reason": reason,
            "lines": lines, **target_fields}


def parse_text(text: str) -> dict[str, str]:
    """The values of a models.conf text, read the way the table is read."""
    return _parse_bytes(text.encode("utf-8"))


def edit_text(text: str, changed: dict[str, str], marks: dict[str, dict | None] | None = None) -> str:
    """`text` with the given values and end-of-line records edited; nothing else moves."""
    return _edit_bytes(text.encode("utf-8"), changed, marks).decode("utf-8")


def candidate_ok(adapter: str, text: str, source_root=None) -> bool:
    """Whether the whole file `text` would pass the same re-validation a write goes through."""
    try:
        _check_candidate(adapter, text.encode("utf-8"), source_root)
    except (ModelSettingsError, model_config.ModelConfigError, ValueError, OSError):
        return False
    return True


def edit_file(adapter: str, build, *, runtime: str | Path | None = None,
              environ: dict[str, str] | None = None, source_root: str | Path | None = None,
              dry_run: bool = False, lock_wait: float | None = None) -> dict[str, object]:
    """Rewrite some lines of the user's models.conf through the steps `set_model` takes.

    The file must already be there and be the complete selected user file. Under the
    file's lock it is read again and `build(text)` says what to change:
    ``{"changed": {key: value}, "marks": {key: record or None}, ...}`` (extra keys ride
    along in the result as `plan`). The result is edited line by line, re-validated as a
    whole, kept as `.bak`, and replaced only if the file is still the bytes that were read.
    Any failure leaves the file as it was. `lock_wait` seconds bound the wait for the lock
    (None waits); a lock not taken raises `SafetyError("lock-timeout")` and writes nothing.
    """
    if adapter not in model_config.ADAPTERS:
        raise ModelSettingsError(f"unknown harness: {adapter!r}")
    runtime_path = model_config.runtime_home(adapter, runtime, environ)
    path = model_config.user_path(adapter, runtime=runtime_path)

    def attempt(commit: bool) -> dict[str, object]:
        if path.is_symlink() or not path.is_file():
            raise ModelSettingsError(f"user config must be a regular non-symlink file: {path}")
        info = os.lstat(path)
        if info.st_nlink != 1:
            raise ModelSettingsError(f"user config has a hardlink alias: {path}")
        raw = path.read_bytes()
        mode = stat.S_IMODE(info.st_mode)
        try:
            _values, receipt = model_config.resolve_config(adapter, runtime=runtime_path,
                                                           source_root=source_root)
        except model_config.ModelConfigError as exc:
            raise ModelSettingsError(f"cannot select user configuration: {exc}") from exc
        if receipt.source != "user":
            raise ModelSettingsError(f"existing user config preserved: {receipt.reason} ({path})")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ModelSettingsError("configuration is not valid UTF-8") from exc
        plan = build(text)
        candidate = _edit_bytes(raw, plan.get("changed", {}), plan.get("marks", {}))
        out = {"operation": "model-edit", "exit": 0, "runtime": adapter, "config_path": str(path),
               "source_reason": receipt.reason, "plan": plan, "backup": None,
               "changed_keys": sorted({*plan.get("changed", {}), *plan.get("marks", {})})}
        if candidate == raw:
            return {**out, "status": "unchanged", "changed_keys": []}
        _check_candidate(adapter, candidate, source_root)
        if not commit:
            return {**out, "status": "planned"}
        backup = _commit(path, raw, mode, False, candidate)
        return {**out, "status": "changed", "backup": str(backup) if backup else None}

    if dry_run:
        return attempt(False)
    with safe_fs.TargetLock(path, wait=lock_wait):
        return attempt(True)


def _mark_key(adapter: str, target: dict[str, str], values: dict[str, str]) -> str:
    """The line of a target that carries its record: the line that names a concrete model."""
    if target["kind"] == "profile":
        key = f"CFG_MODEL_PROFILE_{_key_name(target['profile'])}"
        value = values.get(key, "")
        if not (value.startswith("model/") and value.count(":") == 1):
            raise ModelSettingsUsageError(
                f"{target['name']} does not name a model of its own ({key} is not model/<id>:<effort>); "
                "keep and follow apply to a line that does")
        return key
    key = f"CFG_TIER_{target['tier']}_MODEL"
    if key not in values:
        raise ModelSettingsUsageError(f"{target['name']} has no model line to mark")
    return key


def _inherited_mark(old_model, record, new_model):
    """Carry the tier's effective preference when a profile gets its own line."""
    state = model_follow_mark.cell_state(old_model, record)
    if state["state"] == "keep":
        # Returning to a previous model also means Keep, even without a keep record.
        return model_follow_mark.keep_record(state["date"])
    if state["state"] == "held":
        return model_follow_mark.held_record(state["date"], state["skip"], new_model)
    # An effort-only change keeps the undo history for the same model. A
    # different model follows by default, without the old model's history.
    return record if old_model == new_model and state["why"] == "followed" else None


def _mark_record(current, action):
    if action == "follow":
        return None
    if current and current["kind"] == "keep":
        return current
    return model_follow_mark.keep_record(model_follow_mark.today())


def _set_mark(adapter: str, target_name: str, action: str, *, runtime, environ, source_root,
              dry_run: bool) -> dict[str, object]:
    """`model set <harness> <target> keep|follow`: only the line-end record changes."""
    state = {}

    def build(text: str) -> dict:
        values = parse_text(text)
        target = _resolve_target(adapter, target_name, values, source_root=source_root)
        key = _mark_key(adapter, target, values)
        current = model_follow_mark.read_marks(text).get(key)
        record = _mark_record(current, action)
        value = values[key]
        model = value[len("model/"):].split(":")[0] if value.startswith("model/") else value
        state.update(target=target, key=key, model=model)
        if action == "follow" and current is None:
            return {"changed": {}, "marks": {}}  # no record to take off: the line stays as it is
        return {"changed": {}, "marks": {key: record}}

    edited = edit_file(adapter, build, runtime=runtime, environ=environ, source_root=source_root,
                       dry_run=dry_run)
    target, model, name = state["target"], state["model"], state["target"]["name"]
    if edited["status"] == "unchanged":
        lines = [f"model set: unchanged {adapter} {name} -> {action} ({model})"]
    elif edited["status"] == "planned":
        lines = [f"model set: would {action} {adapter} {name} ({model})"]
    else:
        lines = [f"model set: {adapter} {name} {action} ({model})",
                 f"config: {edited['config_path']}", f"backup: {edited['backup'] or 'none'}"]
    return {"operation": "model-set", "status": edited["status"], "exit": 0, "runtime": adapter,
            "config_path": edited["config_path"], "target": target, "requested_model": action,
            "old_model": model, "new_model": model, "old_budget": None, "new_budget": None,
            "changed_keys": edited["changed_keys"], "backup": edited["backup"],
            "source_reason": edited["source_reason"], "mark": action, "lines": lines}


def get_context_window(adapter: str, *, runtime: str | Path | None = None,
                       environ: dict[str, str] | None = None,
                       source_root: str | Path | None = None) -> dict[str, object]:
    """Read the resolved common context request without touching user state."""
    if adapter not in model_config.ADAPTERS:
        raise ModelSettingsUsageError(f"unknown harness: {adapter!r}")
    values, receipt = model_config.resolve_config(
        adapter, runtime=runtime, environ=environ, source_root=source_root
    )
    value, provenance = model_config.resolve_context_window(values)
    native = {
        "codex": "Codex CLI and App Server model_context_window config",
        "claude": "Claude CLAUDE_CODE_AUTO_COMPACT_WINDOW environment",
        "opencode": "OpenCode selected-model limit.context, capped by installed native context/input limits",
    }[adapter]
    return {
        "operation": "model-context-window-get", "status": "resolved", "exit": 0,
        "runtime": adapter, "config_path": receipt.selected_path,
        "source": receipt.source, "source_reason": receipt.reason,
        "context_window": value, "provenance": provenance,
        "native_application": native, "measured_effective_capacity": False,
        "lines": [
            f"model get: {adapter} context-window={value} ({provenance}; source={receipt.source}/{receipt.reason})",
            f"config: {receipt.selected_path}", f"native application: {native}",
            "effective service capacity is not measured by this query",
        ],
    }


def _parse_bytes(raw: bytes) -> dict[str, str]:
    # Use the project's parser on a private in-memory temporary file without touching user paths.
    fd, name = tempfile.mkstemp(prefix="hearting-model-candidate-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        return model_config.parse_config(name, allow_symlink=False)
    finally:
        # destructive-ok: reason=discard the private candidate parser input; boundary=one mkstemp leaf created by this invocation
        Path(name).unlink(missing_ok=True)
