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
import functools
import json
import os
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import paths


KINDS = ("differs", "missing", "optional")
FIRST = ("missing", "differs", None, "optional")  # shown in this order (None: any other line), so a cut hides the least
EXAMPLE = '{"command": ["python3", "~/my-check.py"]}'
SECONDS = 30
BYTES = 256 * 1024  # read from it at most; a check that prints without end is stopped there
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
    return {"status": "ok", "ok": True, "path": path, "detail": "runs " + _shown(shlex.join(command))}


def check() -> dict:
    """Run the command once. `status`: absent, invalid, not-here, cannot-run, timeout, too-much, stopped, ended or done."""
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
    try:
        status, code, out = _run(argv)
    except (OSError, UnicodeError) as exc:
        here = shutil.which(argv[0]) or os.path.exists(argv[0])
        return {**found, "status": "cannot-run" if here else "not-here", "what": _shown(argv[0]),
                "detail": _shown(getattr(exc, "strerror", None) or exc)}
    said = [line for raw in out.split(b"\n") if (line := _shown(raw.decode("utf-8", "replace")))]
    counts = {kind: sum(line.split()[0] == kind for line in said) for kind in KINDS}
    if status == "done" and code != 0 and not (code == 1 and counts["differs"] + counts["missing"]):
        status = "ended"
        # `python3 ~/my-check.py` without that file: python3 runs and fails, and names the file itself.
        script = argv[1] if len(argv) > 1 and os.path.isabs(argv[1]) else None
        if script and not os.path.exists(script) and not any(counts.values()):
            found["what"], status = _shown(script), "not-here"
            if len(said) == 1 and script in said[0]:
                said = []
    said.sort(key=lambda line: FIRST.index(kind if (kind := line.split()[0]) in KINDS else None))
    return {**found, "status": status, "exit_code": code, "command": _shown(shlex.join(argv)), "counts": counts,
            "lines": [line if len(line) <= WIDTH else line[:WIDTH - 1] + "…" for line in said[:LINES]],
            "more": max(0, len(said) - LINES)}


def _run(argv):
    """`(status, exit code, output)`. It is stopped with its children at SECONDS, at BYTES, or by Ctrl+C,
    which ends the check only: the command that asked still prints its own result."""
    end, status, out = time.monotonic() + SECONDS, "done", b""
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               cwd=Path.home(), env={**os.environ, RUNNING: "1"}, start_new_session=True)
    with process.stdout as pipe:
        try:
            while status == "done":
                # Read once more after it ended; a child it left behind may keep the pipe open.
                ended, left, more = process.poll() is not None, max(0, end - time.monotonic()), b""
                if select.select([pipe], [], [], 0 if ended else min(left, 0.1))[0]:
                    more = os.read(pipe.fileno(), 65536)
                    if not more:
                        process.wait(timeout=left)
                        break
                out += more
                if len(out) > BYTES:
                    status = "too-much"
                elif ended and not more:
                    break
                elif not ended and not left:
                    status = "timeout"
        except subprocess.TimeoutExpired:
            status = "timeout"
        except KeyboardInterrupt:
            status = "stopped"
        if process.returncode is None:
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
    code = process.returncode if status == "done" else None
    # Killed by a signal: numbered as a shell does.
    return status, 128 - code if code is not None and code < 0 else code, out[:BYTES]


@functools.lru_cache(maxsize=1)
def _cleaner():
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    from attempt_view import sanitize
    return sanitize


def _shown(text) -> str:
    """Text fit to show: no terminal controls or credentials in a URL (the viewer's cleaner), always encodable."""
    return _cleaner()(str(text).encode("utf-8", "replace").decode("utf-8")).rstrip()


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
                 "too-much": t("personal_setup.too_much"),
                 "ended": t("personal_setup.ended", code=result["exit_code"])}.get(status)
        counts = t("personal_setup.counts", **result["counts"]) if any(result["counts"].values()) else None
        detail = " · ".join(filter(None, (state, counts))) or t("personal_setup.clean")
    if verify:
        clean = status == "done" and not result["counts"]["differs"] + result["counts"]["missing"]
        out = [("✓" if clean else "!") + " personal-setup.check " + detail]
    else:
        out = [t("personal_setup.head", detail=detail)]
    out.extend("  " + line for line in result.get("lines", ()))
    if result.get("more"):
        out.append("  " + t("personal_setup.more", count=result["more"], command=result["command"]))
    return out
