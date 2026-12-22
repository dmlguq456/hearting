"""The person's own check of this device: which of their settings are missing here.

Hearting does not know a person's own settings; a command of theirs does. One file names
it, `$XDG_CONFIG_HOME/hearting/personal-setup.json`:

    {"command": ["python3", "~/my-check.py"]}

It runs without a shell, from the home directory, with a leading `~` expanded. It prints
one finding a line, the first word naming the kind (`differs <path>`,
`missing <what> <name>`, `optional <what> <name>`), and exits 1 when something differs or
is missing, else 0. A line of any other kind is shown as it is.

`hearting memory join` and `hearting verify` run it once and show what it says. Whatever
it answers, their own result and exit code stay as they were. Nothing here writes.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import paths


KINDS = ("differs", "missing", "optional")
FIRST = ("missing", "differs", None, "optional")  # shown in this order (None: any other line), so a cut hides the least
EXAMPLE = '{"command": ["python3", "~/my-check.py"]}'
SECONDS = 30
LINES = 20
WIDTH = 160
RUNNING = "HEARTING_PERSONAL_SETUP_CHECK"  # set for the command: a `hearting verify` inside it does not start it again


def config_path() -> Path:
    return paths.hearting_config_dir() / "personal-setup.json"


def _command():
    """The command as written, or None without a file; ValueError says what is wrong with it."""
    path = config_path()
    if not os.path.lexists(path):
        return None
    if not path.is_file():
        raise ValueError("not a regular file")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(exc.strerror or "cannot be read") from exc
    except (ValueError, RecursionError) as exc:
        raise ValueError("not valid JSON") from exc
    command = value.get("command") if isinstance(value, dict) else None
    if not (isinstance(command, list) and command and command[0]
            and all(isinstance(part, str) and "\0" not in part for part in command)):
        raise ValueError(f"must look like {EXAMPLE}")
    return command


def validate() -> dict:
    """The `hearting config status` reading; it reads the file and runs nothing."""
    path = str(config_path())
    try:
        command = _command()
    except ValueError as exc:
        return {"status": "invalid", "ok": False, "path": path, "detail": str(exc)}
    if command is None:
        return {"status": "absent", "ok": True, "path": path, "detail": EXAMPLE}
    return {"status": "ok", "ok": True, "path": path, "detail": "runs " + " ".join(command)}


def check() -> dict:
    """Run the command once. `status`: absent, invalid, not-here, cannot-run, timeout, stopped, ended or done."""
    found = {"status": "absent", "path": str(config_path())}
    if RUNNING in os.environ:
        return found
    try:
        command = _command()
    except ValueError as exc:
        return {**found, "status": "invalid", "detail": str(exc)}
    if command is None:
        return found
    argv = [os.path.expanduser(part) for part in command]
    status, code = "done", None
    # Output goes to a file, so a child the command leaves behind never stretches the limit.
    with tempfile.TemporaryFile() as out:
        try:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                       cwd=Path.home(), env={**os.environ, RUNNING: "1"}, start_new_session=True)
        except OSError as exc:
            here = shutil.which(argv[0]) or os.path.exists(argv[0])
            return {**found, "status": "cannot-run" if here else "not-here", "what": argv[0],
                    "detail": exc.strerror or str(exc)}
        try:
            code = process.wait(timeout=SECONDS)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            # Ctrl+C ends the check only: the command that asked still prints its own result.
            status = "stopped" if isinstance(exc, KeyboardInterrupt) else "timeout"
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
        if code is not None and code < 0:
            code = 128 - code  # killed by a signal, numbered as a shell does
        out.seek(0)
        said = [line for line in map(_plain, out) if line]
    counts = {kind: sum(line.split()[0] == kind for line in said) for kind in KINDS}
    if status == "done" and code != 0 and not (code == 1 and counts["differs"] + counts["missing"]):
        status = "ended"
        # `python3 ~/my-check.py` without that file: python3 runs and fails, and names the file itself.
        script = next((part for part in argv[1:] if os.path.isabs(part)), None)
        if script and not os.path.exists(script) and not any(counts.values()):
            found["what"], status = script, "not-here"
            said = [line for line in said if script not in line]
    said.sort(key=lambda line: FIRST.index(kind if (kind := line.split()[0]) in KINDS else None))
    return {**found, "status": status, "exit_code": code, "command": shlex.join(argv), "counts": counts,
            "lines": [line if len(line) <= WIDTH else line[:WIDTH - 1] + "…" for line in said[:LINES]],
            "more": max(0, len(said) - LINES)}


def _plain(raw: bytes) -> str:
    """One line without terminal controls (the viewer's cleaner, which also masks credentials in a URL)."""
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    from attempt_view import sanitize
    return sanitize(raw.decode("utf-8", "replace")).rstrip()


def lines(result: dict, *, verify: bool = False) -> list[str]:
    """What the person reads, in their declared language. `verify` says nothing where no check is set."""
    catalog = str(Path(__file__).resolve().parents[1] / "i18n")
    if catalog not in sys.path:
        sys.path.insert(0, catalog)
    import ui_text
    t, status, path = ui_text.translator(), result["status"], result["path"]
    if status == "absent":
        return [] if verify else [t("personal_setup.absent", path=path, example=EXAMPLE)]
    if status == "invalid":
        detail = t("personal_setup.invalid", path=path, example=EXAMPLE)
    elif status == "not-here":
        detail = t("personal_setup.not_here", what=result["what"], path=path)
    elif status == "cannot-run":
        detail = t("personal_setup.cannot_run", what=result["what"], detail=result["detail"])
    else:
        state = {"timeout": t("personal_setup.timeout", seconds=SECONDS), "stopped": t("personal_setup.stopped"),
                 "ended": t("personal_setup.ended", code=result["exit_code"])}.get(status)
        counts = t("personal_setup.counts", **result["counts"]) if any(result["counts"].values()) else None
        detail = " · ".join(filter(None, (state, counts))) or t("personal_setup.clean")
    if verify:
        clean = status == "done" and result["exit_code"] == 0
        out = [("✓" if clean else "!") + " personal-setup.check " + detail]
    else:
        out = [t("personal_setup.head", detail=detail)]
    out.extend("  " + line for line in result.get("lines", ()))
    if result.get("more"):
        out.append("  " + t("personal_setup.more", count=result["more"], command=result["command"]))
    return out
