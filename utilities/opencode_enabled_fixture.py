"""Test fixture: the shipped OpenCode model table with `deep` and `top` turned on.

The shipped table turns both off. A test of a rule (refusal, relief, replacement,
rendering) needs an OpenCode that can run them, so it keeps this table of its own;
a test of the shipped default reads the shipped file."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
from unittest import mock

SHIPPED = Path(__file__).resolve().parents[1] / "adapters/opencode/config/models.conf"
_ROWS = ("CFG_MODEL_PROFILE_DEEP", "CFG_MODEL_PROFILE_TOP")


def enabled_text(shipped: str | Path = SHIPPED) -> str:
    """The table at `shipped` with both rows running on its balanced-deep tier."""
    text = Path(shipped).read_text(encoding="utf-8")
    for key in _ROWS:
        off = f"\n{key}=off\n"
        if text.count(off) != 1:  # a silent no-op would leave the rule untested
            raise AssertionError(f"{shipped} no longer ships {key}=off")
        text = text.replace(off, f"\n{key}=balanced-deep:xhigh\n")
    return text


def write_config_home(config_home: str | Path, shipped: str | Path = SHIPPED) -> Path:
    """Install the table as the user's own OpenCode config under `config_home`
    (the `XDG_CONFIG_HOME` the test hands to the code under test)."""
    path = Path(config_home) / "opencode/agent-config/models.conf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(enabled_text(shipped), encoding="utf-8")
    return path


def use(case) -> Path:
    """For one test: the table is the user's OpenCode config, in-process and for children."""
    home = tempfile.TemporaryDirectory(prefix="opencode-enabled-")
    case.addCleanup(home.cleanup)
    path = write_config_home(home.name)
    patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": home.name})
    patcher.start()
    case.addCleanup(patcher.stop)
    return path
