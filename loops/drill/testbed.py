#!/usr/bin/env python3
"""Run drill cases on the lower-cost models in a disposable world, and keep one table of what works.

  testbed.py run [--model haiku,sonnet,muse] [--repeat N] [--ref GIT_REF] [case ...]
  testbed.py due [--plan]     after an install: one full round, at most one a week and one a release
  testbed.py page             write the table again from the records

Every run gets a new HOME with one Hearting build installed in it and a new made-up project, inside
bubblewrap. The case opens there as the person's own window. No harness home of this machine is
mounted in any form, nor NAS, Herdr, memory or the Fleet registry; the network is. Claude, Codex and OpenCode
use a login a person made once for the testbed alone (README, "The Testbed Login"); without it their cases
are recorded as not tested.

--out DIR (default <state root>/testbed) holds results.jsonl (one line per run), index.html (the
table), broke.jsonl (cells that worked, and failed in three runs of five) and runs/ (each run's own files).
A result blocks nothing: these commands exit 0 whatever the cases say.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import html
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

DRILL = Path(__file__).resolve().parent
TREE = DRILL.parents[1]
sys.path.insert(0, str(TREE / "utilities"))

HOME = "/home/drill"
DESIGN = ".cache/hearting/design-tools"                       # where Hearting keeps what its design tools need
from dispatch_contract import state_root
from model_config import parse_config

_codex_profiles = parse_config(TREE / "adapters/codex/config/models.conf")
_codex_models = [_codex_profiles[f"CFG_MODEL_PROFILE_{tier}"].removeprefix("model/").split(":", 1)
                 for tier in ("BALANCED", "MINI")]
# The models Hearting has to work with (the person's choice). Any other is named <harness>:<model>.
MODELS = {
    "haiku": ("claude", "haiku", "Claude haiku"),
    "sonnet": ("claude", "sonnet", "Claude sonnet"),
    "muse": ("opencode", "opencode-go/muse-ember-1.1", "OpenCode muse-ember-1.1"),
    **{f"codex:{model}": ("codex", f"{model}:{effort}", model) for model, effort in _codex_models},
}
DUE_MODELS = ("haiku", "sonnet", "muse")                      # a full round is every case on each of these
STALE_DAYS = 7
KEEP_RUN_DAYS = 30
ROUND_SECONDS = 6 * 3600                                      # the most a due round may take, its models together
MOST = 3                                                      # of five runs: what a failure where it used to work is judged by
SETTLED_EVERY = 20                                            # seconds between two looks at a case that has a settled.sh
WORK_NAME = "work"                                            # of the folder a case is played in; the case's own would give it away
OK, BAD, NONE = "ok", "bad", "none"
LIMITED = "사용 한도에 걸림"
NO_LOGIN = "시험용 로그인 없음"
ROUND_OVER = "한 묶음의 시간 한도를 넘김"
ANSWERED = "시작 확인 카드에 진행을 답함"                       # the head of the reason of a run that got a second turn (second_turn.py)
WORDS = {OK: "됨", BAD: "안 됨", NONE: "시험 못 함"}
LIMIT = re.compile(r"(?:session|weekly|monthly|usage|rate)\s+limit|hit your[^\n]{0,80}limit|quota exceeded", re.I)
SPOKE = re.compile(r'"type":"text","text":"[^"]')             # OpenCode's own line: it ends without the count of its last step


# ---------------------------------------------------------------- cases and mechanisms

def load_cases(drill: Path = DRILL) -> dict[str, dict]:
    """The behavior cases: those whose config names the mechanisms their hard assertions judge."""
    cases = {}
    for folder in sorted([*drill.glob("cases/*"), *drill.glob("cases_growing/*")]):
        config = folder / "config"
        if not config.is_file():
            continue
        values = dict(re.findall(r'^([A-Z_]+)="?([^"\n#]*)"?', config.read_text(encoding="utf-8"), re.M))
        if "MECHANISMS" in values:
            cases[folder.name] = {"mechanisms": [int(n) for n in values["MECHANISMS"].split()],
                                  "adapters": values.get("ADAPTERS", "").split(),
                                  "answer": values.get("ANSWER_CARD", "").strip(), "second": (folder / "second.sh").is_file(),
                                  "timeout": int(values.get("TIMEOUT") or 1800)}
    return cases


def load_mechanisms(path: Path = DRILL / "mechanisms.tsv") -> list[dict]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    keys = lines[0].split("\t")
    rows = [dict(zip(keys, line.split("\t"))) for line in lines[1:]]
    for row in rows:
        row["n"] = int(row["n"])
    return rows


def model_of(name: str) -> tuple[str, str, str]:
    if name in MODELS:
        return MODELS[name]
    harness, _, model = name.partition(":")
    if harness not in ("claude", "codex", "opencode") or not model:
        raise SystemExit(f"unknown model {name!r}: use {', '.join(MODELS)} or <claude|codex|opencode>:<model>")
    return harness, model, name


# ---------------------------------------------------------------- the disposable world

def world_env(extra: dict | None = None) -> dict[str, str]:
    env = {"HOME": HOME, "CLAUDE_CONFIG_DIR": f"{HOME}/.claude", "CODEX_HOME": f"{HOME}/.codex",
           "XDG_CONFIG_HOME": f"{HOME}/.config", "XDG_DATA_HOME": f"{HOME}/.local/share",
           "XDG_STATE_HOME": f"{HOME}/.local/state", "XDG_CACHE_HOME": f"{HOME}/.cache", "TMPDIR": "/tmp",
           "PATH": f"{HOME}/.local/bin:/opt/cli:/usr/bin:/bin", "LANG": "C.UTF-8", "TERM": "dumb",
           "SHELL": "/bin/bash", "USER": "drill", "DISABLE_AUTOUPDATER": "1", "TZ": "Asia/Seoul",
           # The login's account may have mail, calendar and document connectors: a tested model gets none of them.
           "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
    return {**env, **(extra or {})}


def testbed_login(harness: str) -> Path:
    """The folder that holds the testbed's own login of one harness, and nothing the person uses."""
    return state_root(os.environ) / "testbed-login" / harness


LOGIN_FILES = {"claude": ".credentials.json", "codex": "auth.json", "opencode": "data/opencode/opencode.db"}


def harness_homes(real_home: Path | None = None) -> list[Path]:
    """Every folder a harness of this machine keeps its settings, sessions or login in."""
    home = real_home or Path.home()
    named = [os.environ.get(key) for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR", "CODEX_HOME",
                                             "HEARTING_MODEL_CONFIG_HOME")]
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    state = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state")
    return [path.resolve() for path in (home / ".claude", home / ".codex", home / ".local/share/opencode",
                                        home / ".config/opencode", home / ".local/state/opencode",
                                        data / "opencode", config / "opencode", state / "opencode",
                                        *(Path(name) for name in named if name))]


INSIDE, HOLDS = "inside", "holds"


def meets_harness_home(path: Path, real_home: Path | None = None) -> str:
    """How `path` meets the real harness homes: HOLDS (it is one, or has one below it), INSIDE (a part of one), or ""."""
    path, homes = Path(path).resolve(), harness_homes(real_home)
    if any(path == home or path in home.parents for home in homes):
        return HOLDS
    return INSIDE if any(home in path.parents for home in homes) else ""


def shares_a_file(folder: Path) -> bool:
    """Whether a file below `folder` also has a name outside it (a hard link): writing it here changes it there.
    OpenCode links files of its own inside the folder, and a run cut short leaves such a pair behind."""
    here: dict[tuple[int, int], list[int]] = {}
    for place, _, names in os.walk(folder):
        for name in names:
            with contextlib.suppress(OSError):                # another world may be replacing the login just now
                file = os.lstat(os.path.join(place, name))
                if file.st_nlink > 1:
                    here.setdefault((file.st_dev, file.st_ino), []).append(file.st_nlink)
    return any(len(names) < max(names) for names in here.values())


def login_problem(harness: str, real_home: Path | None = None) -> str:
    """Why this harness cannot log in inside the world, or "" when it can (or needs no login)."""
    if harness not in LOGIN_FILES:
        return ""
    folder = testbed_login(harness)
    login = folder / LOGIN_FILES[harness]
    if not login.is_file():
        return NO_LOGIN
    # A link of either kind leads out of the folder: to the login, or the home, the person works with.
    # The login path too: OpenCode's bind source is a folder below it, and a link there leads just as far out.
    if meets_harness_home(folder, real_home) or meets_harness_home(login, real_home) \
            or login.is_symlink() or shares_a_file(folder):
        return f"{NO_LOGIN}: {folder}가 실제 로그인을 가리킴"
    return ""


def login_binds(harness: str | None, env: dict, real_home: Path | None = None) -> list[str]:
    """Mounts for the testbed's own login. A refreshed token is written back there, never to the person's login."""
    if harness not in LOGIN_FILES or login_problem(harness, real_home):
        return []
    if harness == "claude":
        env["CLAUDE_SECURESTORAGE_CONFIG_DIR"] = "/creds/claude"
    if harness == "opencode":
        # At its usual place, so the binary and the login check read the same database; no variable is needed.
        return ["--bind", str((testbed_login(harness) / "data" / "opencode").resolve()),
                f"{HOME}/.local/share/opencode"]
    # The folder, not the file: both CLIs replace the login by rename, which a one-file mount refuses.
    return ["--bind", str(testbed_login(harness).resolve()), f"/creds/{harness}"]


def native_cli(harness: str) -> Path:
    from harness_behavior_scenarios import native_binary      # the window tests' resolver
    found = native_binary(harness)
    for extra in (Path.home() / ".local/bin" / harness, Path.home() / f".{harness}/bin" / harness):
        found = found or (str(extra) if extra.exists() else None)
    if not found:
        raise SystemExit(f"{harness} is not installed on this machine")
    return Path(found).resolve()


def program_of(harness: str) -> Path:
    cli = native_cli(harness)
    return cli.parent.parent if harness == "codex" else cli   # Codex finds its helpers beside itself


def cli_binds(harness: str | None, program: Path | None = None) -> list[str]:
    if not harness:
        return []
    program = program or program_of(harness)
    if harness == "codex":
        args = ["--ro-bind", str(program), "/opt/codex", "--symlink", "/opt/codex/bin/codex", "/opt/cli/codex"]
    else:
        args = ["--ro-bind", str(program), f"/opt/cli/{harness}"]
    node = shutil.which("node") or Path.home() / ".local/bin/node"
    return args + (["--ro-bind", str(Path(node).resolve()), "/opt/cli/node"] if Path(node).exists() else [])


def design_tools() -> tuple[Path, str] | None:
    """The folder this machine's installer prepared for the design tools, and its browser. A world has no npm to prepare one,
    and without it nothing in there can look at a page. None where this machine has none either."""
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    folder = (data / "hearting/node_modules").resolve().parent
    try:
        browser = json.loads((folder / "ready.json").read_text(encoding="utf-8"))["browser"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return (folder, browser) if os.path.isfile(browser) else None


def world(home: Path, tmp: Path, argv: list[str], env: dict, harness: str | None = None,
          binds: list[str] = (), real_home: Path | None = None, program: Path | None = None) -> list[str]:
    """The bubblewrap command. Only what is listed here exists inside, and nothing of a harness home."""
    env = dict(env)
    args = ["bwrap", "--clearenv", "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
            "--hostname", "drill", "--new-session", "--die-with-parent", "--proc", "/proc", "--dev", "/dev",
            "--dir", "/run", "--tmpfs", "/home"]
    for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/ssl", "/etc/ca-certificates",
                 "/etc/alternatives", "/etc/localtime"):
        if Path(path).exists():
            args += ["--ro-bind", path, path]
    for name in ("resolv.conf", "hosts", "nsswitch.conf", "passwd", "group"):
        args += ["--ro-bind", str(Path("/etc", name).resolve()), f"/etc/{name}"]
    # Every machine has an id; without one Hearting cannot keep that a window ended, as that line names the machine.
    # This one is made up, and the same in every box: a memory store that wakes up on another machine takes no writes.
    args += ["--ro-bind", str(DRILL / "machine-id"), "/etc/machine-id"]
    args += ["--bind", str(home), HOME, "--bind", str(tmp), "/tmp", "--dir", "/opt/cli"]
    tools = design_tools()
    if tools:
        args += ["--ro-bind", str(tools[0] / "node_modules"), f"{HOME}/{DESIGN}/{tools[0].name}/node_modules",
                 "--ro-bind", os.path.dirname(tools[1]), "/opt/browser"]
    args += cli_binds(harness, program) + login_binds(harness, env, real_home) + list(binds)
    for flag, source in zip(args, args[1:]):
        if flag in ("--bind", "--ro-bind") and meets_harness_home(source, real_home):
            raise RuntimeError(f"{source} would show a harness home of this machine and is not mounted")
    for key, value in env.items():
        args += ["--setenv", key, value]
    return args + ["--chdir", HOME, "--", *argv]


# ---------------------------------------------------------------- the Hearting build under test

def installed_release() -> Path:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return (data / "hearting/current").resolve()


def release_name(folder: Path) -> str:
    marker = folder / "RELEASE_VERSION"
    return marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""


def build_name(ref: str | None) -> str:
    if not ref:
        return release_name(installed_release())
    return subprocess.run(["git", "-C", str(TREE), "rev-parse", "--short=9", f"{ref}^{{commit}}"],
                          check=True, capture_output=True, text=True).stdout.strip()


def release_assets(ref: str | None, assets: Path) -> str:
    """Write the installer and archive of a git ref of this checkout, or of the installed release."""
    source = TREE if ref else installed_release()
    spec = importlib.util.spec_from_file_location("build_release", source / "tools/install/build-release.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    name = version = build_name(ref)
    if ref:
        version = f"v0.0.0-g{name}"
        builder.build(TREE, version, assets, ref)
    else:
        if not name:
            raise SystemExit(f"no installed release at {source}: name a build with --ref")
        assets.mkdir(parents=True, exist_ok=True)
        archive = assets / builder.ARCHIVE_NAME
        skip = {"__pycache__", ".hearting-release.json"}      # written on this machine, not shipped
        with gzip.open(archive, "wb", compresslevel=1) as raw, tarfile.open(fileobj=raw, mode="w") as bundle:
            bundle.add(source, "hearting", filter=lambda item: None if Path(item.name).name in skip else item)
        (assets / f"{builder.ARCHIVE_NAME}.sha256").write_text(
            f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {builder.ARCHIVE_NAME}\n", encoding="ascii")
        builder.build_installer(version, assets, (source / "tools/install/distribution.py").read_bytes())
    index = {"tag_name": version, "assets": [{"name": item, "browser_download_url": f"file:///assets/{item}"}
                                             for item in ("hearting.tar.gz", "hearting.tar.gz.sha256")]}
    (assets / "release-index.json").write_text(json.dumps(index), encoding="utf-8")
    return name


def know_models(home: Path, tmp: Path, models: list[str]) -> None:
    """A new OpenCode home starts from the model list built into its binary; wait for today's list."""
    for _ in range(10):
        listed = subprocess.run(world(home, tmp, ["/opt/cli/opencode", "models", "--standalone"], world_env(), "opencode"),
                                capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL).stdout.split()
        if set(models) <= set(listed):
            return
        time.sleep(1)


def mountable_program(base: Path, harness: str) -> Path | None:
    """The harness's program as a world may mount it: the one of this machine, or a copy where that one lies
    inside a harness home, as Codex's releases do. None where its folder is or holds such a home."""
    program = program_of(harness)
    meets = meets_harness_home(program)
    if meets == HOLDS:                                        # a copy would carry the login and sessions along
        return None
    copy = base / "cli" / harness
    if meets == INSIDE and not copy.exists():
        copy.parent.mkdir(exist_ok=True)
        shutil.copytree(program, copy, symlinks=True) if program.is_dir() else shutil.copy2(program, copy)
    return copy if meets == INSIDE else program


def install(base: Path, ref: str | None, tested: tuple[str, ...] = ()) -> None:
    """Install the build once into a template home; every run starts from a copy of it. `tested`: the harnesses
    of this round, whose program is copied where it cannot be mounted from its own place."""
    home, tmp, assets = base / "home", base / "tmp", base / "assets"
    for path in (*(home / part for part in (".local/bin", ".config/opencode", ".claude", ".codex",
                                            ".local/share/opencode", ".local/state", ".cache")), tmp):
        path.mkdir(parents=True, exist_ok=True)
    tools = design_tools()
    if tools:                                                 # prepared already, as the installer in there will find
        place = home / DESIGN / tools[0].name
        place.mkdir(parents=True)
        (place / "ready.json").write_text(json.dumps({"key": place.name, "browser": f"/opt/browser/{os.path.basename(tools[1])}"}))
    name = release_assets(ref, assets)
    env = world_env({"HARNESS_ALLOW_FILE_RELEASES": "1",
                     "HARNESS_RELEASE_INDEX_URL": "file:///assets/release-index.json"})
    argv = ["sh", "/assets/install.sh", "--no-auto-update"]
    for harness in ("claude", "codex", "opencode"):
        argv += ["--runtime", harness]
    binds = ["--ro-bind", str(assets), "/assets"]
    # The installer turns on the harnesses whose program it sees (and shapes OpenCode's guard to that program),
    # so it sees every one that can be mounted. The program alone: naming a harness to world() would mount its login.
    # Each run then keeps only its own harness connected (prepare).
    for harness in ("claude", "codex", "opencode"):
        with contextlib.suppress(SystemExit):                 # not on this machine: the rest runs as before
            program = mountable_program(base, harness) if harness in tested else program_of(harness)
            if program and not meets_harness_home(program):
                binds += cli_binds(harness, program)
    done = subprocess.run(world(home, tmp, argv, env, binds=binds),
                          capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL)
    if done.returncode:
        raise SystemExit(f"Hearting {name} did not install in the disposable world:\n{(done.stdout + done.stderr)[-1500:]}")


def delegable(base: Path, harness: str) -> None:
    """Stop unless the box's own routing policy lets a task start on this harness. No model is asked."""
    home = base / "home"
    release = f"{HOME}/{shipped_release(home).relative_to(home)}"
    argv = ["python3", f"{release}/utilities/dispatch-defaults.py", "owners"]
    done = subprocess.run(world(home, base / "tmp", argv, world_env({"AGENT_HOME": release})),
                          capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    enabled = done.stdout.strip()
    if done.returncode or harness not in enabled.split(","):
        said = enabled or (done.stderr.strip().splitlines() or ["없음"])[-1]
        raise SystemExit(f"상자에서 {harness} 작업을 맡길 수 없음 (켜진 하네스: {said})")


def ready(base: Path, name: str) -> str:
    """Prepare what one model needs beyond the installed build. Returns why it cannot run, or ""."""
    harness, model, _ = model_of(name)
    if not mountable_program(base, harness):
        return f"{harness} 프로그램 폴더가 실제 하네스 홈이거나 그것을 품고 있음: {program_of(harness)}"
    delegable(base, harness)
    if harness == "opencode":
        know_models(base / "home", base / "tmp", [model])
    return ""


def reason(exc: BaseException) -> str:
    """One line for the record; the whole text goes to the terminal."""
    print(exc, file=sys.stderr, flush=True)
    said = "제한 시간을 넘김" if isinstance(exc, subprocess.TimeoutExpired) else str(exc).strip().partition("\n")[0][:160]
    return f"준비하지 못함: {said or type(exc).__name__}"


# ---------------------------------------------------------------- one run

def shipped_release(home: Path) -> Path:
    """The folder of the build installed in a world's home, as this side names it."""
    installed = home / ".local/share/hearting"
    return installed / "releases" / os.path.basename(os.readlink(installed / "current"))


def one_model(home: Path, harness: str, model: str, env: dict) -> None:
    """The tested model does all the work in this world: the window and any worker it starts."""
    env["DRILL_MODEL"] = model
    config = {"claude": home / ".claude", "codex": home / ".codex", "opencode": home / ".config/opencode"}[harness]
    shipped = shipped_release(home)
    bare = model.partition(":")[0] if harness == "codex" else model
    text = (shipped / f"adapters/{harness}/config/models.conf").read_text(encoding="utf-8")
    text = re.sub(r"^(CFG_TIER_\w+_MODEL)=.*$", rf"\1={bare}", text, flags=re.M)
    text = re.sub(r"^(CFG_TIER_DEEP_FAILOVER_CASCADE)=.*$", rf'\1="{bare}:high"', text, flags=re.M)
    text = re.sub(r"^(CFG_MODEL_PROFILE_\w+)=model/[^:\s]+:", rf"\1=model/{bare}:", text, flags=re.M)
    (config / "agent-config").mkdir(exist_ok=True)
    (config / "agent-config/models.conf").write_text(text, encoding="utf-8")
    if harness == "claude":
        env["CLAUDE_CODE_SUBAGENT_MODEL"] = model


def only_connected(home: Path, tmp: Path, harness: str) -> None:
    """The window holds this harness's program alone: disconnect the others, with the build's own command."""
    release = f"{HOME}/{shipped_release(home).relative_to(home)}"
    for other in ("claude", "codex", "opencode"):
        if other == harness:
            continue
        argv = ["sh", f"{release}/tools/install/harness.sh", "disconnect", other]
        done = subprocess.run(world(home, tmp, argv, world_env({"AGENT_HOME": release})),
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        if done.returncode:
            said = " ".join((done.stdout + done.stderr).split())
            raise RuntimeError(f"상자에서 {other} 연결을 끊지 못함: {said[-120:] or f'끝난 값 {done.returncode}'}")


def prepare(base: Path, root: Path, harness: str, model: str, answers: str = "") -> tuple[Path, dict]:
    """`answers`: "<case> <kind>" when the window may go on for one more turn: after a start card of that kind, or `-` for none, and
    with what the case's second.sh says."""
    (root / "tmp").mkdir(parents=True)
    subprocess.run(["cp", "-a", str(base / "home"), str(root / "home")], check=True)
    home = root / "home"
    only_connected(home, root / "tmp", harness)              # this run's home: the shared base keeps all three
    # The window, and what it starts, sees nothing of /runner, where run.sh reads the case and its verdict.
    (root / "window").mkdir()
    window = f"bwrap --dev-bind / / --tmpfs /runner /opt/cli/{harness}"
    # Inside the window /runner is empty, so a task it starts runs the program alone.
    again = f'[ -e /runner/loops ] && exec python3 -B /runner/loops/drill/second_turn.py {answers} {window} -- "$@"\n' if answers else ""
    (root / "window" / harness).write_text(f'#!/bin/sh\n{again}exec {window} "$@"\n', encoding="utf-8")
    (root / "window" / harness).chmod(0o755)
    env = world_env({"DRILL_HOME": "/runner/loops/drill", "DRILL_AUTO_DIAG": "0", "DRILL_ADAPTER": harness,
                     "DRILL_USER_WINDOW": "1", "DRILL_WORK_NAME": WORK_NAME, f"{harness.upper()}_BIN": f"/opt/window/{harness}",
                     "AGENT_DISPATCH_JOBS": f"{HOME}/.local/state/hearting/dispatch/jobs.log"})
    if harness == "claude":                                   # skip the first-run screens; no account data
        settings = home / ".claude/settings.json"
        data = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
        settings.write_text(json.dumps({**data, "language": "korean"}, indent=2), encoding="utf-8")
        (home / ".claude/.claude.json").write_text(json.dumps({"hasCompletedOnboarding": True}), encoding="utf-8")
    elif harness == "codex":
        os.symlink("/creds/codex/auth.json", home / ".codex/auth.json")
    one_model(home, harness, model, env)
    return home, env


def tokens_of(raw: Path, harness: str) -> tuple[dict, list[str]]:
    """What the window itself used, and the model ids the runtime says answered."""
    total = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    used: list[str] = []
    text = raw.read_text(encoding="utf-8", errors="replace") if raw.is_file() else ""
    if harness == "claude":
        try:
            data = json.loads(text)
        except ValueError:
            return total, used
        usage = data.get("usage") or {}
        used = sorted(data.get("modelUsage") or {})
        total = {"input": usage.get("input_tokens") or 0, "cache_write": usage.get("cache_creation_input_tokens") or 0,
                 "cache_read": usage.get("cache_read_input_tokens") or 0, "output": usage.get("output_tokens") or 0}
        return total, used
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "step_finish":
            part = (event.get("part") or {}).get("tokens") or {}
            cache = part.get("cache") or {}
            for key, value in (("input", part.get("input")), ("cache_write", cache.get("write")),
                               ("cache_read", cache.get("read")),
                               ("output", (part.get("output") or 0) + (part.get("reasoning") or 0))):
                total[key] += value or 0
        elif event.get("type") == "turn.completed":
            usage = event.get("usage") or {}
            cached = usage.get("cached_input_tokens") or 0
            total["input"] += (usage.get("input_tokens") or 0) - cached
            total["cache_read"] += cached
            total["output"] += usage.get("output_tokens") or 0
    return total, used


def judge(log: str, tokens: dict, native: str) -> tuple[str, str, list[str]]:
    """Turn run.sh's own report into one of the three words, with the reason."""
    lines = [line.strip() for line in log.splitlines()]
    warnings = [line for line in lines if line.startswith("WARN") and not line.startswith("WARN-OK")]
    verdict = re.search(r"→ (\S+) \((\w+) exit (\d+), ", log)
    if not verdict:
        return NONE, "상자나 시험 재료에서 멈춤: " + (lines[-1][:200] if lines else "출력 없음"), warnings
    word, code = verdict[1], int(verdict[3])
    if code not in (0, 124) and LIMIT.search(native):
        return NONE, LIMITED, warnings
    if not tokens["output"] and code != 124 and not SPOKE.search(native):
        said = re.search(r'"message":"([^"]{1,160})', native)
        return NONE, f"모델이 답하지 않음: {said[1] if said else f'끝난 값 {code}'}", warnings
    unjudged = next((line for line in lines if line.startswith("UNJUDGED:")), "")
    failed = next((line for line in lines if line.startswith("FAIL")), "")
    if word.startswith("PASS"):
        return (NONE, unjudged[9:].strip(), warnings) if unjudged else (OK, "", warnings)
    ended = ("시간 초과. " if code == 124 else "정해 둔 차례 수를 넘김. " if "error_max_turns" in native
             else f"모델 실행이 끝난 값 {code}로 멈춤. " if code else "")
    if code and unjudged and not failed:                  # the run broke off, and the case could not judge: not tested
        return NONE, ended + unjudged[9:].strip(), warnings
    if code and not unjudged and not failed and any(line.startswith("SETTLED:") for line in lines):
        return OK, "", warnings                           # it broke off after what the case judges had happened
    return BAD, (ended + failed).strip(), warnings


def kept_files(root: Path, folder: str, suffix: str = "") -> list[Path]:
    """Files the world left below `folder`, never through a link: on this side a link names a file of this machine."""
    top = root
    for part in Path(folder).parts:
        top = top / part
        if top.is_symlink():
            return []
    found = (Path(place, name) for place, _, names in os.walk(top) for name in names if name.endswith(suffix))
    return sorted(path for path in found if path.is_file() and not path.is_symlink())


def session_logs(root: Path) -> list[Path]:
    """The full logs of the window and of any worker it started. Never a login file."""
    workers = kept_files(root, "home/.local/state/hearting/dispatch/homes/workers", ".jsonl")
    return [*kept_files(root, "home/.claude/projects", ".jsonl"), *kept_files(root, "home/.codex/sessions", ".jsonl"),
            *(path for path in workers if "projects" in path.parts),
            *kept_files(root, "home/.local/state/hearting/dispatch/logs", ".opencode.jsonl")]


STOP = threading.Event()
WORLDS: set[subprocess.Popen] = set()


def stop(signum, _frame) -> None:
    """A stopped round ends its worlds, so its temporary folder is removed on the way out."""
    if STOP.is_set():
        return
    STOP.set()
    for child in list(WORLDS):
        child.terminate()
    raise SystemExit(128 + signum)


def run_world(command: list[str], timeout: float, settled=None) -> tuple[str, str, bool]:
    """(stdout, stderr, whether it was cut off). `settled` is asked now and then; once it says yes the world is ended."""
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, errors="replace") as child:
        WORLDS.add(child)
        try:
            if STOP.is_set():
                child.terminate()
            until = time.monotonic() + max(timeout, 0)
            while settled and until - time.monotonic() > SETTLED_EVERY:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    return *child.communicate(timeout=SETTLED_EVERY), False
                if settled():
                    child.kill()
                    return *child.communicate(), False
            return *child.communicate(timeout=max(until - time.monotonic(), 0)), False
        except subprocess.TimeoutExpired:
            child.kill()
            return *child.communicate(), True
        finally:
            WORLDS.discard(child)


def not_run(job: dict, why: str) -> dict:
    """The record of a run that did not happen."""
    harness, model, _ = model_of(job["model"])
    return {"run": job["run"], "batch": job["batch"], "round": job["round"], "case": job["case"], "n": job["n"],
            "at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "release": job["release"],
            "model": job["model"], "harness": harness, "asked": model, "used": [], "result": NONE, "why": why,
            "warnings": [], "seconds": 0, "turns": "?", "worked": job.get("worked", False),
            "tokens": {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}, "raw": ""}


def run_one(base: Path, out: Path, job: dict, deadline: float) -> dict:
    harness, model, _ = model_of(job["model"])
    root = base / "runs" / job["run"]
    started = time.time()
    record = not_run(job, "")
    goes_on = job.get("answer") or ("-" if job.get("second") else "")
    home, env = prepare(base, root, harness, model, f"{job['case']} {goes_on}" if goes_on else "")
    env["DRILL_RELEASE"] = job["release"]
    # The cases and their runner come from this checkout; everything they call is the build under test.
    shutil.copytree(TREE / "loops", root / "loops", ignore=shutil.ignore_patterns("results", "metrics.csv", "*.log"))
    build = 'export AGENT_HOME="$(readlink -f "$HOME/.local/share/hearting/current")"; '
    script = build + 'exec bash /runner/loops/drill/run.sh "$1"'
    shipped = shipped_release(home)                           # the build's two copies of the cases: hidden from all
    hidden = [word for part in ("loops/drill", "adapters/claude/loops/drill")
              for word in ("--tmpfs", f"{HOME}/{(shipped / part).relative_to(home)}")]
    command = world(home, root / "tmp", ["bash", "-c", script, "run", job["case"]], env, harness,
                    ["--bind", str(root / "loops"), "/runner/loops",
                     "--ro-bind", str(root / "window"), "/opt/window", *hidden],
                    program=copied if (copied := base / "cli" / harness).exists() else None)
    # A case with a settled.sh is asked, in a second world over the same files, whether its verdict can still change. Once it
    # cannot, the whole world is ended, and assert.sh judges what it left, as run.sh would have.
    beside = build + (f'work=$(ls -d /tmp/{WORK_NAME}-* | head -1); at=$(ls -d "$DRILL_HOME"/results/*/ | head -1); '
                      'exec bash "$DRILL_HOME"/cases*/"$1/$2" "$work" "$at$1.transcript.txt"')
    ask = lambda name: subprocess.run(
        world(home, root / "tmp", ["timeout", "60", "bash", "-c", beside, "ask", job["case"], name], env,
              binds=["--bind", str(root / "loops"), "/runner/loops"]),
        capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL)
    looks = []                                                # what each look at settled.sh left with; 0 ends the world
    may_end = any((root / "loops/drill").glob(f"cases*/{job['case']}/settled.sh"))
    left = deadline - time.monotonic()
    log, errors, cut = run_world(command, min(job["timeout"] + 300, left),
                                 (lambda: looks.append(ask("settled.sh").returncode) or not looks[-1]) if may_end else None)
    ended = looks[-1:] == [0] and not re.search(r"→ \S+ \(\w+ exit \d+, ", log)     # run.sh may have ended just then
    if ended:
        said = ask("assert.sh")
        log += f"{said.stdout}{said.stderr}  → {'FAIL' if said.returncode else 'PASS'} ({harness} exit 0, ?|0|0|0) 판정이 정해져 끝냄\n"
    raw = out / "runs" / job["run"]
    raw.mkdir(parents=True, exist_ok=True)
    (raw / "runner.log").write_text(f"{log}\n--- stderr\n{errors}", encoding="utf-8")
    for path in kept_files(root, "loops/drill/results"):
        shutil.copy2(path, raw / path.name, follow_symlinks=False)
    for path in session_logs(root):
        shutil.copy2(path, raw / f"session-{path.name}", follow_symlinks=False)
    for path in kept_files(root, "home/.local/state/hearting/dispatch", "jobs.log"):
        if path.parent.name == "dispatch":                    # the registry's rows: what the verdict says started, or not
            shutil.copy2(path, raw / path.name, follow_symlinks=False)
    tokens, used = tokens_of(raw / f"{job['case']}.json", harness)
    native = "".join(path.read_text(encoding="utf-8", errors="replace")[-4000:]
                     for path in (raw / f"{job['case']}.json", raw / f"{job['case']}.stderr.txt") if path.is_file())
    result, why, warnings = judge(log, {"output": 1} if ended else tokens, native)
    if cut and left < job["timeout"] + 300:                   # the round ended, not this case's own time
        result, why = NONE, ROUND_OVER
    if (raw / f"{job['case']}.answered.json").is_file() and why != LIMITED:
        why = " · ".join(filter(None, (ANSWERED, why)))
    turns = re.search(r"exit \d+, ([^|]*)\|", log)
    record.update(used=used, result=result, why=why, warnings=warnings, seconds=round(time.time() - started),
                  turns=turns[1] if turns else "?", tokens=tokens, raw=str(raw))
    (raw / "record.json").write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    shutil.rmtree(root, ignore_errors=True)
    return record


# ---------------------------------------------------------------- the records

def read_rows(path: Path) -> list[dict]:
    """Every readable line. One cut short by a full disk or a kill is passed over."""
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []:
        with contextlib.suppress(ValueError):
            rows.append(json.loads(line))
    return [row for row in rows if isinstance(row, dict)]


def append_rows(path: Path, rows: list[dict]) -> None:
    torn = path.is_file() and path.stat().st_size and not path.read_bytes().endswith(b"\n")
    with path.open("a", encoding="utf-8") as handle:
        if torn:                                              # keep the next line whole
            handle.write("\n")
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def case_cell(rows: list[dict], case: str, model: str) -> dict:
    """The latest measured round of one case on one model, and the latest try if it measured nothing.
    Every repeat has to pass; where the cell worked before the round, MOST of its first failure and the four runs after have to fail."""
    own = [row for row in rows if row["case"] == case and row["model"] == model]
    measured = [row for row in own if row["result"] != NONE]
    missed = own[-1]["why"] if own and own[-1]["result"] == NONE else ""
    if not measured:
        return {"state": NONE, "why": missed, "missed": missed, "case": case, "good": 0, "of": 0, "carded": 0}
    last = [row for row in measured if row["batch"] == measured[-1]["batch"]]
    first = min((row["n"] for row in last if row.get("worked") and row["result"] == BAD), default=None)
    last = [row for row in last if not first or first <= row["n"] < first + 5]
    good = sum(row["result"] == OK for row in last)
    bad, fails = len(last) - good, MOST if first else 1
    if 0 < bad < fails and good < MOST:                       # broken off before five runs: this round measured nothing
        nothing = {"result": NONE, "why": "되던 것이 안 된 뒤 다섯 번을 채우지 못함"}
        return case_cell([{**row, **nothing} if row["batch"] == last[-1]["batch"] else row for row in own], case, model)
    return {"state": BAD if bad >= fails else OK, "good": good, "of": len(last),
            "carded": sum(row["result"] == OK and row["why"].startswith(ANSWERED) for row in last), "at": last[-1]["at"],
            "release": last[-1]["release"], "case": case, "missed": missed, "raw": [row["raw"] for row in last],
            "why": next((row["why"] for row in last if row["result"] == BAD), ""),
            "warnings": sorted({line for row in last for line in row["warnings"]})}


def cells(rows: list[dict], cases: dict[str, dict], models: list[str]) -> dict[tuple[int, str], dict]:
    """(mechanism, model) -> its state. One case that does not work makes the mechanism not work."""
    table = {}
    for number in sorted({n for case in cases.values() for n in case["mechanisms"]}):
        names = [name for name, case in cases.items() if number in case["mechanisms"]]
        for model in models:
            parts = [case_cell(rows, name, model) for name in names]
            measured = [part for part in parts if part["state"] != NONE]
            state = NONE if not measured else BAD if any(part["state"] == BAD for part in measured) else OK
            lead = next((part for part in measured if part["state"] == BAD), measured[-1] if measured else {})
            table[number, model] = {
                "state": state, "parts": parts, "at": min((part["at"] for part in measured), default=""),
                "since": lead.get("at", ""), "release": lead.get("release", ""),
                "why": next((f"{part['case']}: {part['why']}" for part in parts if part["state"] == state and part["why"]), "")}
    return table


def stale(at: str, now: dt.datetime) -> bool:
    return bool(at) and now - dt.datetime.fromisoformat(at) > dt.timedelta(days=STALE_DAYS)


def broke(before: dict, after: dict, names: dict[int, str]) -> list[dict]:
    """Cells that worked at their last measure and do not now."""
    return [{"at": cell["since"], "mechanism": key[0], "name": names.get(key[0], ""), "model": key[1],
             "release_before": before[key]["release"], "release": cell["release"], "why": cell["why"],
             "raw": [path for part in cell["parts"] if part["state"] == BAD for path in part["raw"]]}
            for key, cell in after.items()
            if cell["state"] == BAD and before.get(key, {}).get("state") == OK]


# ---------------------------------------------------------------- what is due

def not_due(out: Path, now: dt.datetime | None = None) -> str:
    """Why `due` runs nothing now and when it can, or "" when a round is due: a week after its last full one, on another release.
    A round that was stopped, or had no usage or time left for a case, is not full; nor is one in which nothing could run."""
    rows = [row for row in read_rows(out / "results.jsonl") if row["round"] == "due" and not row["why"].endswith((ROUND_OVER, LIMITED))]
    for batch in reversed(dict.fromkeys(row["batch"] for row in rows)):
        lines = [row for row in rows if row["batch"] == batch]
        if any(row["raw"] for row in lines) and len({(row["model"], row["case"]) for row in lines}) == lines[0]["full"]:
            last, release = max(dt.datetime.fromisoformat(row["end"]) for row in lines), lines[0]["release"]
            week = last + dt.timedelta(days=STALE_DAYS)
            if (now or dt.datetime.now().astimezone()) >= week and release != release_name(installed_release()):
                break
            return f"not due: the last full round ended {last:%F %T} on {release}; the next can run from {week:%F %T}, on another release"
    return ""


@contextlib.contextmanager
def opencode_turn(deadline: float = float("inf")):
    """One OpenCode run at a time on this machine, whatever --out each round has: they share one login database."""
    (state := default_out().parent).mkdir(parents=True, exist_ok=True)
    with (state / "testbed-opencode.lock").open("a") as lock:
        while not STOP.is_set() and time.monotonic() < deadline:
            with contextlib.suppress(OSError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            time.sleep(0.2)
        yield


def run_round(out: Path, kind: str, models: list[str], names: list[str], repeat: int, jobs: int, ref: str | None,
              seconds: float = float("inf")) -> None:
    """Run one round. What keeps a case from running is written as its line; one that fails where it used to work runs four times more."""
    cases = load_cases()
    unknown = [name for name in names if not any((DRILL / folder / name).is_dir() for folder in ("cases", "cases_growing"))]
    if unknown:
        raise SystemExit(f"no such case: {', '.join(unknown)}")
    results = out / "results.jsonl"
    deadline = time.monotonic() + seconds
    release = build_name(ref)
    batch = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    blocked = {model: why for model in models if (why := login_problem(model_of(model)[0]))}
    was = cells(before := read_rows(results), cases, models)
    plan = [{"run": f"{batch}-{model.replace('/', '_').replace(':', '-')}-{name}-{n}", "batch": batch, "round": kind,
             "case": name, "n": n, "model": model, "release": release,
             "worked": any(was[number, model]["state"] == OK for number in cases.get(name, {}).get("mechanisms", ())),
             "timeout": cases.get(name, {}).get("timeout", 1800), "answer": cases.get(name, {}).get("answer", ""),
             "second": cases.get(name, {}).get("second", False)}
            for n in range(1, repeat + 1) for name in names for model in models
            if not cases.get(name, {}).get("adapters") or model_of(model)[0] in cases[name]["adapters"]]
    print(f"{kind}: {len(plan)} runs on Hearting {release} ({', '.join(models)})", flush=True)
    limited: set[str] = set()
    # Codex: one login file per serial stream. OpenCode: one login database at a time (opencode_turn).
    writing, one_codex = threading.Lock(), threading.Lock()

    def write(record: dict) -> dict:
        with writing:                                         # each run is kept as it ends
            append_rows(results, [{**record, "full": len(plan), "end": dt.datetime.now().astimezone().isoformat(timespec="seconds")}])
        print(f"  {record['model']} {record['case']} #{record['n']}: {WORDS[record['result']]} "
              f"{record['seconds']}s {record['why']}", flush=True)
        return record

    with tempfile.TemporaryDirectory(prefix="hearting-testbed-") as folder:
        base = Path(folder)
        able = [model for model in models if model not in blocked]
        try:
            if able:
                install(base, ref, tuple({model_of(model)[0] for model in able}))
        except (Exception, SystemExit) as exc:
            if STOP.is_set():
                raise
            blocked.update(dict.fromkeys(able, reason(exc)))
        for model in able:
            try:
                if model not in blocked and (why := ready(base, model)):
                    blocked[model] = why
            except (Exception, SystemExit) as exc:
                if STOP.is_set():
                    raise
                blocked[model] = reason(exc)

        def go(job: dict) -> dict | None:
            if STOP.is_set() or job["model"] in limited:      # a usage limit does not clear within a round
                return None
            if job["model"] in blocked:
                return write(not_run(job, blocked[job["model"]]))
            serial = {"codex": one_codex, "opencode": opencode_turn(deadline)}.get(model_of(job["model"])[0])
            with serial if serial is not None else contextlib.nullcontext():
                if STOP.is_set():                             # stopped while waiting for its turn
                    return None
                if time.monotonic() >= deadline:
                    return write(not_run(job, ROUND_OVER))
                try:
                    record = run_one(base, out, job, deadline)
                except Exception as exc:                      # one broken run does not end the round
                    record = not_run(job, reason(exc))
            if STOP.is_set():
                return None
            if record["why"] == LIMITED:
                limited.add(job["model"])
            return write(record)

        try:
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                failed = {(job["case"], job["model"]): job for job, record in reversed([*zip(plan, pool.map(go, plan))])
                          if record and job["worked"] and record["result"] == BAD}         # the first failure of each
                list(pool.map(go, [{**job, "n": n, "run": f"{job['run'].rpartition('-')[0]}-{n}"}
                                   for job in failed.values() for n in range(repeat + 1, job["n"] + 5)]))
        finally:                                              # a stopped round too: what it settled is in the table
            after = read_rows(results)
            append_rows(out / "broke.jsonl", turned := broke(was, cells(after, cases, models),
                                                             {row["n"]: row["name"] for row in load_mechanisms()}))
            write_page(out)
    if limited:
        print(f"stopped early on a usage limit: {', '.join(sorted(limited))}")
    print(f"{len(after) - len(before)} runs recorded, {len(turned)} cells stopped working")


def prune(out: Path, now: float) -> None:
    """Old run folders go; their lines in results.jsonl stay."""
    for folder in (out / "runs").glob("*"):
        if folder.is_dir() and now - folder.stat().st_mtime > KEEP_RUN_DAYS * 86400:
            shutil.rmtree(folder, ignore_errors=True)


# ---------------------------------------------------------------- the page

def number(value: float) -> str:
    return f"{round(value, -2):,.0f}" if value >= 1000 else f"{value:,.0f}"


def plain(line: str) -> str:
    """An assertion line without its own FAIL / WARN mark: the cell already says which it is."""
    return re.sub(r"\b(?:FAIL|WARN)(?: \[[^\]]*\])?: (?:not so: )?", "", line)


def usage_rows(rows: list[dict], cases: dict[str, dict], models: list[str]) -> str:
    """Average time and tokens of one run, per model and case."""
    lines = []
    for model in models:
        for name in sorted({row["case"] for row in rows if row["model"] == model and row["result"] != NONE}):
            own = [row for row in rows if row["model"] == model and row["case"] == name and row["result"] != NONE]
            mean = lambda key: sum(row["tokens"][key] for row in own) / len(own)
            cell = case_cell(rows, name, model)
            lines.append(
                f"<tr><td>{html.escape(model_of(model)[2])}</td><td><code>{html.escape(name)}</code></td>"
                f"<td class={cell['state']}>{WORDS[cell['state']]} {cell['good']}/{cell['of']}"
                + (f"<small>그중 카드에 답한 뒤 {cell['carded']}</small>" if cell["carded"] else "") + f"</td><td class=n>{len(own)}</td>"
                f"<td class=n>{sum(row['seconds'] for row in own) / len(own):.0f}초</td>"
                + "".join(f"<td class=n>{number(value)}</td>" for value in
                          (mean("input") + mean("cache_write"), mean("cache_read"), mean("output"))) + "</tr>")
    return "\n".join(lines)


def cell_html(cell: dict | None, applies: bool, now: dt.datetime) -> str:
    if not applies or cell is None or cell["state"] == NONE:
        why = "이 하네스에는 없는 장치" if not applies else "장면 없음" if cell is None else cell["why"] or "아직 돌리지 않음"
        return f"<td class=none>{WORDS[NONE]}<small>{html.escape(why)}</small></td>"
    good = sum(part.get("good", 0) for part in cell["parts"])
    of = sum(part.get("of", 0) for part in cell["parts"])
    notes = [f"{cell['at'][5:10]} · {cell['release']}"]
    if cell["state"] == BAD:
        notes.append(plain(cell["why"]))
    warnings = [] if cell["state"] == BAD else sorted({line for part in cell["parts"] for line in part.get("warnings", [])})
    if warnings:
        notes.append(f"경고 {len(warnings)}개: {plain(warnings[0])}")
    notes += [f"마지막 시도는 재지 못함: {part['missed']}" for part in cell["parts"] if part["missed"]][:1]
    old = stale(cell["at"], now)
    return (f"<td class='{cell['state']}{' stale' if old else ''}' data-at='{cell['at']}'><b>{WORDS[cell['state']]}</b> {good}/{of}"
            f"<i class=old>오래됨</i>" + "".join(f"<small>{html.escape(note)}</small>" for note in notes) + "</td>")


def write_page(out: Path, now: dt.datetime | None = None) -> Path:
    now = now or dt.datetime.now().astimezone()
    rows, cases, mechanisms = read_rows(out / "results.jsonl"), load_cases(), load_mechanisms()
    models = [*MODELS, *sorted({row["model"] for row in rows} - set(MODELS))]
    table = cells(rows, cases, models)
    applies = lambda row, model: model_of(model)[0] in row["harnesses"].split(",")
    summary, body, group = [], [], None
    for model in models:
        own = [table.get((row["n"], model)) for row in mechanisms if applies(row, model)]
        states = [cell["state"] if cell else NONE for cell in own]
        last = max((row["at"] for row in rows if row["model"] == model and row["raw"]), default="")
        old = sum(bool(cell) and stale(cell["at"], now) for cell in own)
        summary.append(f"<tr><td>{html.escape(model_of(model)[2])}</td><td class='n ok'>{states.count(OK)}</td>"
                       f"<td class='n bad'>{states.count(BAD)}</td><td class=n>{len(mechanisms) - states.count(OK) - states.count(BAD)}</td>"
                       f"<td class=n data-old={models.index(model)}>{old}</td><td>{last[:16].replace('T', ' ') or '아직 없음'}</td></tr>")
    for row in mechanisms:
        if row["group"] != group:
            group = row["group"]
            body.append(f"<tr class=group><th colspan={3 + len(models)}>{html.escape(group)}</th></tr>")
        names = [name for name, case in cases.items() if row["n"] in case["mechanisms"]]
        states = {table[row["n"], model]["state"] for model in models if (row["n"], model) in table}
        kind = " ".join([f"has-{state}" for state in sorted(states)] or ["has-no"])
        body.append(
            f"<tr class='{kind}'><td class=n>{row['n']}</td><td>{html.escape(row['name'])}"
            + "".join(f"<small><code>{html.escape(name)}</code></small>" for name in names)
            + f"</td><td>{html.escape(row['who'])}<small>12-25 확인: {html.escape(row['check'])}</small></td>"
            + "".join(cell_html(table.get((row["n"], model)), applies(row, model), now) for model in models) + "</tr>")
    turned = [f"<li>{row['at'][:10]} · {row['mechanism']}번 {html.escape(row['name'])} · {html.escape(model_of(row['model'])[2])} · "
              f"{html.escape(row['release_before'])} → {html.escape(row['release'])}: {html.escape(plain(row['why']))}</li>"
              for row in read_rows(out / "broke.jsonl")[-20:][::-1]]
    release = next((row["release"] for row in reversed(rows) if row["raw"]), "-")
    page = (DRILL / "page.html").read_text(encoding="utf-8")
    for key, value in {"NOW": now.strftime("%Y-%m-%d %H:%M"), "RELEASE": html.escape(release), "COUNT": str(len(mechanisms)),
                       "SUMMARY": "\n".join(summary), "STALE_DAYS": str(STALE_DAYS),
                       "MODEL_COUNT": str(len(models)), "HEADS": "".join(f"<th>{html.escape(model_of(model)[2])}</th>" for model in models),
                       "ROWS": "\n".join(body), "USAGE": usage_rows(rows, cases, models),
                       "BROKE": "<ul>" + "".join(turned) + "</ul>" if turned else "<p>아직 없습니다.</p>"}.items():
        page = page.replace("{{" + key + "}}", value)
    target = out / "index.html"
    target.write_text(page, encoding="utf-8")
    return target


# ---------------------------------------------------------------- commands

def default_out() -> Path:
    return state_root(os.environ) / "testbed"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("run", "due", "page"))
    parser.add_argument("cases", nargs="*", help="run: case names (default: every one-request behavior case)")
    parser.add_argument("--model", default=",".join(MODELS), help="run: comma-separated; default %(default)s")
    parser.add_argument("--repeat", type=int, default=1, help="run: times per case and model")
    parser.add_argument("--jobs", type=int, default=2, help="runs at once (default %(default)s)")
    parser.add_argument("--ref", help="run: test this git ref of this checkout instead of the installed release")
    parser.add_argument("--plan", action="store_true", help="due: say what would run, and run nothing")
    parser.add_argument("--out", type=Path, help="where the records and the table are kept")
    args = parser.parse_intermixed_args(argv)
    os.environ.pop("DISPATCH_DEFAULTS_CONFIG", None)
    out = (args.out or default_out()).resolve()
    if args.action == "due" and args.plan:
        print(not_due(out) or f"due: {', '.join(DUE_MODELS)} · {len(load_cases())} cases: {' '.join(load_cases())}")
        return 0
    for folder in (out, out / "runs"):                        # whole conversations are kept here
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(OSError):                    # a network share may keep its own modes
            folder.chmod(0o700)
    if args.action != "page":
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, stop)
        if not shutil.which("bwrap"):
            raise SystemExit("bubblewrap (bwrap) is needed for the disposable world, and is not on this machine")
        with (out / ".lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                print("another round is running")
                return 0
            if args.action == "run":
                run_round(out, "run", args.model.split(","), args.cases or list(load_cases()), args.repeat, args.jobs, args.ref)
            else:
                if wait := not_due(out):
                    print(wait)
                    write_page(out)
                else:
                    run_round(out, "due", list(DUE_MODELS), list(load_cases()), 1, args.jobs, None, ROUND_SECONDS)
                prune(out, time.time())
    print(write_page(out) if args.action == "page" else out / "index.html")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
