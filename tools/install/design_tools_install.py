#!/usr/bin/env python3
"""The design tools' packages and browser, prepared once for every installed release.

A release is sealed and carries no ``node_modules``, so ``tools/design-mcp`` (the
design MCP server, the page checks and the converter) could not load there. Node
looks for packages in every folder above a file, so one link beside ``releases/``
serves all of them, and nothing is written inside a release:

    <data root>/node_modules -> <cache>/hearting/design-tools/<key>/node_modules

The key is the lock file and the machine, so a new release with the same lock file
downloads nothing. Ready means the headless browser really drew a page here once.
The tools start the very browser file that drew it, so a shell and a timer that name
different browser folders do not download for each other.
A checkout keeps its own ``node_modules`` and is left alone.

``HARNESS_NO_NODE_INSTALL=1`` skips this along with the Node install.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time

import paths
import safe_fs
import session_shell_install as shell

ROOT = Path(__file__).resolve().parents[2]
SECONDS = 600  # for a caller that is not on a clock itself
UNAVAILABLE = 69  # EX_UNAVAILABLE, as the design wrappers already answer
LOAD = ("await Promise.all(['@modelcontextprotocol/sdk/server/mcp.js','zod','playwright','sharp','pptxgenjs']"
        ".map((name) => import(name)))")
# Prints the browser's own file, so a later look can tell when it is gone without starting it.
SHOW = """
import { chromium } from "playwright";
const server = await chromium.launchServer({ headless: true });
const browser = await chromium.connect(server.wsEndpoint());
const page = await browser.newPage();
await page.setContent("<h1>ready</h1>");
await page.screenshot();
await browser.close();
const file = server.process().spawnfile;
await server.close();
console.log(file);
"""


class Gap(Exception):
    """What the tools still miss: the end of a ``design_tools.gap_*`` message key and its detail."""

    def __init__(self, reason, detail=""):
        super().__init__(reason, detail)
        self.reason, self.detail = reason, detail


def _source():
    return ROOT / "tools" / "design-mcp"


def _link():
    """Where Node looks from this release, or None: a checkout has its own packages."""
    if ROOT.parent.name != "releases" or not (ROOT / ".hearting-release.json").is_file():
        return None
    return ROOT.parent.parent / "node_modules"


def _assets():
    key = hashlib.sha256((_source() / "package-lock.json").read_bytes()
                         + f"\0{platform.system()}\0{platform.machine()}".encode()).hexdigest()[:24]
    return paths.xdg_cache_home() / "hearting" / "design-tools" / key


def _opted_out():
    return os.environ.get("HARNESS_NO_NODE_INSTALL") == "1"


def _packages(target):
    return (target / "node_modules" / "playwright" / "cli.js").is_file()


def _ready(target):
    try:
        record = json.loads((target / "ready.json").read_text())
        return record["key"] == target.name and _packages(target) and os.path.isfile(record["browser"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _runtime():
    """``(node, npm, env)``; node is None when this host has none new enough."""
    finder = shell._finder()
    node, npm, env = shell._runtime(finder)
    return (None if not node or finder._below_minimum(node) else node), npm, env


def _cause(output):
    """The line of a tool's output that names the cause, short enough for one sentence."""
    from personal_setup import _shown  # no terminal controls, no credentials in a URL
    said = [line for raw in output.splitlines() if (line := _shown(raw).strip())]
    named = [line for line in said if re.search(r"\b(error|failed|cannot)\b", line, re.IGNORECASE)]
    return (named or said or [""])[0][:160]


def _failure(text):
    """The gap an error of the tools or of their browser stands for."""
    names = []
    loader = re.search(r"(/.*): error while loading shared libraries: ([^:\s]+):", text)
    if loader:  # it stops at the first one; ldd names them all
        try:
            listed = subprocess.run(["ldd", loader[1]], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            listed = ""
        names = re.findall(r"(\S+) => not found", listed) or [loader[2]]
    for marker in ("Missing libraries:", "apt-get install"):  # Playwright's own check, a list in a drawn box
        _before, found, rest = text.partition(marker)
        if found and not names:  # an empty box line ends it
            names = re.findall(r"\blib[\w.+-]*\w", re.split(r"\n\W*\n", rest)[0])
    if names:
        return Gap("browser_libraries", ", ".join(dict.fromkeys(names)))
    if "Executable doesn't exist" in text:
        return Gap("browser_download")
    if "Cannot find package" in text or "Cannot find module" in text:
        return Gap("unfinished")
    return Gap("browser_start", _cause("\n".join(re.findall(r"\[err\] (.+)", text)) or text))


def _ours(link):
    return link.is_symlink() and Path(os.readlink(link)).parts[-4:-2] == ("hearting", "design-tools")


def _point(link, target):
    """Move the shared link to ``target``; a ``node_modules`` that is not ours stays."""
    wanted = str(target / "node_modules")
    if os.path.lexists(link):
        if not _ours(link):
            raise Gap("packages", f"{link} is not Hearting's")
        if os.readlink(link) == wanted:
            return
    leaf = safe_fs.authority(link, owner="design-tools:shared-packages", allowed_paths=(link,),
                             expected=safe_fs.capture_state(link))
    try:
        safe_fs.atomic_write_symlink(leaf, wanted, target_is_directory=True)
    except safe_fs.SafetyError:
        if not link.is_symlink() or os.readlink(link) != wanted:  # else another preparation just did
            raise


def _say_fetching():
    """Tell whoever waits that a download begins. On the terminal itself, because an updater
    keeps what its activation prints; without one, on stderr."""
    try:
        with open("/dev/tty", "w", errors="replace") as terminal:
            print(_text("fetching"), file=terminal)
    except OSError:
        print(_text("fetching"), file=sys.stderr)


def _build(link, target, end):
    """Whatever is missing, in order; a part that is done is not done again."""
    def left():
        seconds = end - time.monotonic()
        if seconds <= 0:
            raise Gap("unfinished")
        return seconds

    node, npm, env = _runtime()
    if not node:
        raise Gap("node")
    told = not _packages(target)
    if told:
        if not npm:
            raise Gap("npm")
        seconds = left()
        _say_fetching()
        try:
            shell.build_packages(_source(), target, node=node, npm=npm, env=env, timeout=seconds, whole=_packages,
                                 probe=["--input-type=module", "-e", LOAD], failed="design tools build failed")
        except shell.BuildFailed as exc:
            raise Gap("packages", _cause(exc.output)) from exc
    if not link.exists():  # packages without a browser never replace a set that works
        _point(link, target)
    # Run from the published folder: the browser cache is shared with other projects and
    # keeps a browser while the folder that asked for it exists. Never sweep theirs.
    install = [node, "node_modules/playwright/cli.js", "install", "chromium", "--only-shell"]
    with shell.private_folder() as (folder, run):  # an unfinished download goes with it
        env = dict(env or os.environ, PLAYWRIGHT_SKIP_BROWSER_GC="1", TMPDIR=str(folder))
        if not told:
            _code, plan = run([*install, "--dry-run"], cwd=target, env=env, timeout=left())
            places = re.findall(r"Install location:\s*(.+)", plan)
            if not all(os.path.isfile(os.path.join(place, "INSTALLATION_COMPLETE")) for place in places):
                _say_fetching()
        code, output = run(install, cwd=target, env=env, timeout=left())
        if code:
            raise Gap("browser_download", _cause(output))
        code, output = run([node, "--input-type=module", "-e", SHOW], cwd=target, env=env, timeout=left())
    if code:
        raise _failure(output)
    (target / "ready.json").write_text(json.dumps({"key": target.name, "browser": output.strip().splitlines()[-1]}))


def ensure(*, deadline=None):
    """Prepare what this release still misses. Returns the `Gap` that is left, or None."""
    link = _link()
    if link is None or _opted_out():
        return None
    target = _assets()
    try:
        if not _ready(target):
            _build(link, target, deadline or time.monotonic() + SECONDS)
        _point(link, target)
        return None
    except Gap as gap:
        left = gap
    except subprocess.TimeoutExpired:
        left = Gap("unfinished")
    shell._write(target.parent / "gap.json", (json.dumps(
        {"key": target.name, "reason": left.reason, "detail": left.detail}, ensure_ascii=False) + "\n").encode())
    return left


def gap():
    """What this release still misses, as its last preparation left it; nothing is started or fetched."""
    link = _link()
    if link is None or _opted_out():
        return None
    target = _assets()
    if _ready(target) and _ours(link) and link.exists():
        return None
    node, npm, _env = _runtime()
    if not node:
        return Gap("node")
    if not npm and not _packages(target):
        return Gap("npm")
    try:
        record = json.loads((target.parent / "gap.json").read_text())
        if record["key"] == target.name and record["reason"] not in ("node", "npm"):
            return Gap(record["reason"], record["detail"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return Gap("unfinished")


def _text(name, **fields):
    """One ``design_tools.*`` line in the person's declared language."""
    catalog = str(Path(__file__).resolve().parents[1] / "i18n")
    if catalog not in sys.path:
        sys.path.insert(0, catalog)
    import ui_text
    return ui_text.translator()("design_tools." + name, **fields)


def line(found):
    """The one sentence for a `Gap`."""
    return _text("gap_" + found.reason, detail=f" ({found.detail})" if found.detail else "")


def main(argv):
    """For the tools themselves: ``node`` prints the Node to run them with; ``gap`` reads the
    error they met on stdin and prints the one line that says what is missing."""
    if argv == ["node"]:
        node = _runtime()[0]
        print(node or line(Gap("node")), file=sys.stdout if node else sys.stderr)
        return 0 if node else UNAVAILABLE
    if argv != ["gap"]:
        print("usage: design_tools_install.py node|gap", file=sys.stderr)
        return 64
    found = _failure(sys.stdin.read())
    if found.reason in ("unfinished", "browser_download"):  # not prepared, and an update may not do it here
        if _link() is None:
            found = Gap("checkout", str(_source()))
        elif _opted_out():
            found = Gap("opted_out")
    print(line(gap() or found))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
