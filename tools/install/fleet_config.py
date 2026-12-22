"""Installer bridge to Fleet's single preference reader and create-once template."""
import importlib.util
import json
from pathlib import Path

import safe_fs


def _module():
    spec = importlib.util.spec_from_file_location(
        # The running installer owns this reader. AGENT_HOME can instead name
        # an activation target (including a minimal/older source without Fleet).
        "_hearting_fleet_config", Path(__file__).resolve().parents[1] / "fleet/config.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ensure(*, dry_run=False):
    return _module().ensure(dry_run=dry_run)


def validate():
    return _module().validate()


def herdr_disconnected() -> bool:
    """Whether `hearting disconnect herdr` was the person's last word: `"herdr": "disconnected"`.

    Absent, or in a file that cannot be read, it says nothing and Herdr is treated as before.
    """
    try:
        value = json.loads(_module().config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(value, dict) and value.get("herdr") == "disconnected"


def set_herdr_disconnected(disconnected: bool) -> bool:
    """Write or take back that one key, every other key kept. True when the file changed."""
    if herdr_disconnected() == disconnected:
        return False
    path = _module().config_path()
    with safe_fs.TargetLock(path):
        before = safe_fs.capture_state(path, include_payload=True)
        if before.kind not in ("missing", "file"):
            raise ValueError(f"{path} must be a regular file")
        text = (before.payload or b"{}").decode("utf-8")
        value = json.loads(text)
        if not isinstance(value, dict):
            raise ValueError(f"{path} must contain a JSON object")
        value.pop("herdr", None)
        if disconnected:
            value["herdr"] = "disconnected"
        auth = safe_fs.authority(path, owner="fleet-config:herdr", allowed_paths=(path,), expected=before)
        body = json.dumps(value, ensure_ascii=False, indent=2 if "\n" in text.strip() else None) + "\n"
        safe_fs.atomic_write_bytes(auth, body.encode("utf-8"), before.mode or 0o600, expected=before,
                                   create_parents=True)
    return True
