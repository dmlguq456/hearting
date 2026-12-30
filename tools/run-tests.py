#!/usr/bin/env python3
"""Full-suite test runner (C-3/C-4). stdlib-only.

Collects every ``*.test.py`` / ``*.test.sh`` / ``test_*.py`` file in the repo
(symlinks not followed), runs each suite in isolation, and classifies results
against a known-failure baseline (tools/test-baseline.tsv) and an isolation
opt-out declaration (tools/test-isolation.tsv).

Isolation is owned by a single helper, build_isolated_env(), so the
definition cannot drift. There is no code path that hands a suite subprocess
the caller's real (ambient) environment — the runtime the caller invoked this
script from is never propagated. See owner addendum A: an "ambient" execution
profile does not exist here on purpose. The only dependency exception is a
symlink to PyYAML when it is installed in the enabled parent user site; no
other parent user-site package or startup customization is exposed.

A one-off command outside the suites (``python3 -I -B utilities/x.py``, ``node ...``)
gets the same environment from ``run-tests.py --direct-run <command...>``: none of
the caller's AGENT_*, HEARTING_*, HERDR_* or other state-path variables, and HOME,
XDG_*_HOME and TMPDIR inside a private root removed afterwards. Start it from a
scratch project directory, not from the checkout: the project root is still read
from the working directory (utilities/artifact-root.sh), so a run started inside
a checkout reaches that checkout's real `.agent_reports` and `.agent_runtime`.

The post-run live-state leak sweep classifies each newly appeared path under
the live-state root by *positive* evidence only, never by absence of it:

* ``LIVE-STATE-LEAK``  -- one of this run's own suite PGIDs was observed
  holding the path open, or the path is under a fixture root this run
  registered. Fatal in every mode.
* ``LIVE-STATE-OBSERVED-FOREIGN`` -- a PGID this run never spawned was
  observed holding it open (a concurrent session). Advisory, never fatal.
* ``LIVE-STATE-UNATTRIBUTED`` -- neither. The samplers poll open fds, so any
  fast open/write/close falls here whoever wrote it. Reported loudly (one
  line per path plus ``live-state-unattributed=N``) but fatal only under
  ``--strict-leak-sweep``, which declares a single-tenant environment (CI).
"""
from __future__ import annotations

import argparse
import atexit
import datetime
import hashlib
import json
import math
import os
import py_compile
import re
import shutil
import signal
import site
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "utilities") not in sys.path:
    sys.path.insert(0, str(ROOT / "utilities"))
DEFAULT_TIMEOUT = 600
DEFAULT_JOBS = 4

# --timeout bounds one suite attempt, not the run: several hung suites in one
# worker slot add up, and a CI step killed at its own limit leaves no report
# (2026-11-10: shard 5 held its runner for 45 minutes and uploaded nothing).
# --deadline bounds the whole run. Past it a running suite is stopped as a
# timeout and an unstarted one is reported without running, so the report and
# the stuck suite's name still reach the caller. Monotonic seconds, or None.
_RUN_DEADLINE: float | None = None
DEADLINE_NOT_STARTED = "run-tests: not started; the --deadline run budget was spent\n"
DEADLINE_STOPPED = "run-tests: stopped at the --deadline run budget\n"
# A suite cut by the run budget reports kind "deadline", never "timeout": a
# baseline or flaky-timing row that allows a suite's own timeout must not turn
# a spent run budget (or a suite that never ran) into KNOWN-FAIL and exit 0.
# "deadline" is not an expected_failure_kind, so no baseline row can allow it.
RUN_DEADLINE_KIND = "deadline"


def _deadline_remaining() -> float | None:
    if _RUN_DEADLINE is None:
        return None
    return _RUN_DEADLINE - time.monotonic()


def deadline_not_started_result(relpath: str, profile: str) -> "SuiteResult":
    result = SuiteResult(relpath, 124, True, "", DEADLINE_NOT_STARTED, 0.0, profile)
    result.run_deadline = "not-started"
    return result

# This suite repeatedly activates all three runtime projections in both linked
# and packaged modes. Running it beside other install/projection suites makes
# its strict-doctor assertions depend on host load (the same GitHub runner
# fingerprint has produced both ``exit-nonzero`` and ``assertion`` failures).
# Keep it in the full corpus and report, but run it only after the profile's
# parallel batch has drained. A suite that rewrites repository files does it in
# its own copy (tools/checkout-copy.sh), so none waits here for that reason.
# hook_perf_budget measures wall-clock hook budgets; beside a parallel batch the
# same code measured 3.4-3.6 s on CI against 2.15 s serially.
# inline_finish keeps several cores busy. As the heaviest suite it started beside
# three other heavy ones on whatever shard held it: 342-565 s over 16 CI runs, and
# past the 600 s suite limit when a neighbor was busy too. Alone it took 319 s.
SERIAL_SUITES = frozenset({
    "tools/install/projection-completeness.test.sh",
    "utilities/hook_perf_budget.test.py",
    "utilities/inline_finish.test.py",
})

PRUNE_DIRS = {".git", ".dispatch", "__pycache__", "node_modules",
    # Artifact roots are never test corpus: a stale repo copy under
    # .agent_reports/_scratch/ once inflated the census 295 -> 1240 suites and
    # made the full run hang past every timeout (2026-08-30). Repo-local
    # dispatch state is likewise runtime data and may contain nested runtime
    # plugin caches with unrelated vendor tests.
    ".agent_reports", ".claude_reports",
}

EXPECTED_FAILURE_KINDS = {"exit-nonzero", "timeout", "error", "missing-binary", "assertion"}
ISOLATION_PROFILES = ("isolated", "installed-layout", "live-registry", "ci-like")

BASELINE_COLUMNS = [
    "suite_path",
    "test_id",
    "expected_failure_kind",
    "isolation_profile",
    "reason",
    "defect_id",
    "review_by",
    "fingerprint",
]
ISOLATION_COLUMNS = ["suite_path", "needs", "reason", "defect_id", "review_by"]

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------


def is_suite_name(name: str) -> bool:
    return name.endswith(".test.py") or name.endswith(".test.sh") or (
        name.startswith("test_") and name.endswith(".py")
    )


def collect_suites(root: Path) -> list[Path]:
    suites: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in PRUNE_DIRS]
        for name in filenames:
            if is_suite_name(name):
                p = Path(dirpath) / name
                if p.is_symlink():
                    continue
                suites.append(p)
    suites.sort()
    return suites


def suites_named_by(root: Path, patterns: list[str]) -> list[Path] | None:
    """The suites when every --select pattern is one suite file's own path, else None.

    Workers run one suite at a time, and walking the tree to find a file they
    already named was half of that run's requests on a NAS checkout. Anything
    the walk would judge differently (a glob, a folder, a missing or linked
    file, a pruned folder) returns None and takes the walk.
    """
    suites: set[Path] = set()
    for pattern in patterns:
        rel = PurePosixPath(pattern)
        if (rel.is_absolute() or rel.as_posix() != pattern or not is_suite_name(rel.name)
                or any(char in pattern for char in "*?[")
                or any(part == ".." or part in PRUNE_DIRS for part in rel.parts[:-1])):
            return None
        suite = root / rel
        if not suite.is_file() or any((root / part).is_symlink() for part in (rel, *rel.parents[:-1])):
            return None
        suites.add(suite)
    return sorted(suites) or None


def suite_relpath(root: Path, suite: Path) -> str:
    return suite.relative_to(root).as_posix()


def glob_match(relpath: str, pattern: str) -> bool:
    import fnmatch

    return fnmatch.fnmatch(relpath, pattern) or fnmatch.fnmatch(relpath, pattern.rstrip("/") + "/*")


# --changed picks suites by file name only, so a worker can run the tests that
# touch a change without guessing their names. Import graphs and other
# inference stay out: a changed file with no paired test is listed, not guessed.
CHANGED_DEFAULT_BASE = "origin/main"


class ChangedFilesError(Exception):
    """The changed-file list could not be read, so nothing runs."""


def changed_files(root: Path, base: str) -> tuple[str, list[str]]:
    """Return the merge-base of BASE and HEAD and every file changed since it.

    The list holds committed, staged, unstaged and untracked (not ignored)
    files, relative to ``root``. Old and new names of a rename both appear.
    """
    git = resolve_git_executable()
    if git is None:
        raise ChangedFilesError("git was not found (set RUN_TESTS_GIT to its path)")
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}

    def git_out(*args: str) -> str:
        try:
            done = subprocess.run([git, "-C", str(root), *args], env=env,
                                  capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ChangedFilesError(f"git {args[0]} did not finish: {exc}") from None
        if done.returncode != 0:
            reason = last_nonempty_line(done.stderr) or f"exit {done.returncode}"
            raise ChangedFilesError(f"git {args[0]}: {reason}")
        return done.stdout

    try:
        merge_base = git_out("merge-base", base, "HEAD").strip()
    except ChangedFilesError as exc:
        raise ChangedFilesError(
            f"cannot find the base {base!r}: {exc} (pass another base: --changed <ref>)"
        ) from None
    diffed = git_out("diff", "--name-only", "--no-renames", "--relative", "-z", merge_base)
    untracked = git_out("ls-files", "--others", "--exclude-standard", "-z")
    paths = {p for p in (diffed + untracked).split("\0") if p}
    return merge_base, sorted(paths)


def _name_key(name: str) -> str:
    return name.replace("-", "_")


def _suite_stem(name: str) -> str:
    """`a-b.test.py`, `a-b.test.sh` and `test_a-b.py` all read as `a_b`."""
    if name.endswith((".test.py", ".test.sh")):
        return _name_key(name[:-len(".test.py")])
    return _name_key(name[len("test_"):-len(".py")])


def select_changed_suites(root: Path, changed: list[str],
                          relpaths: list[str]) -> tuple[list[str], list[str]]:
    """Pick the suites a changed-file list touches, with one reason line each.

    A changed suite runs itself. Any other changed file runs the suites beside
    it -- in its folder or a `tests/` folder there -- named after it, alone or
    followed by a dot (`run-tests.py` -> `run_tests.test.py`, `x.sh` ->
    `x.case.test.sh`, `tests/test_x.py`); `-` and `_` read alike. A changed file
    with neither is listed as having no paired test.
    """
    collected = set(relpaths)
    stems_by_dir: dict[str, list[tuple[str, str]]] = {}
    for rel in relpaths:
        folder, name = rel.rpartition("/")[::2]
        stems_by_dir.setdefault(folder, []).append((_suite_stem(name), rel))
    chosen: list[str] = []
    lines: list[str] = []
    for path in changed:
        folder, name = path.rpartition("/")[::2]
        if is_suite_name(name):
            if path in collected:
                chosen.append(path)
                lines.append(f"changed: run {path} (changed test)")
            else:
                state = "deleted" if not (root / path).exists() else "not collected"
                lines.append(f"changed: no paired test for {path} ({state})")
            continue
        key = _name_key(os.path.splitext(name)[0])
        beside = (folder, f"{folder}/tests" if folder else "tests")
        pairs = [rel for d in beside for stem, rel in stems_by_dir.get(d, ())
                 if stem == key or stem.startswith(key + ".")]
        for rel in pairs:
            chosen.append(rel)
            lines.append(f"changed: run {rel} (same name as {path})")
        if not pairs:
            lines.append(f"changed: no paired test for {path}")
    return list(dict.fromkeys(chosen)), lines


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------

_PASSTHROUGH_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TZ")
_EXPLICIT_UNSET_KEYS = (
    "AGENT_HOME",
    "AGENT_DISPATCH_JOBS",
    "HARNESS_STATE_ROOT",
    "CLAUDE_HOME",
    "AGENT_ROUTE_FILE",
    "AGENT_ROUTE_ID",
    "AGENT_ROUTE_NODE",
    "AGENT_ARTIFACT_ROOT",
    # The interactive pane's herdr connection. A suite that runs the real hooks with a
    # fake session id must not reach the live herdr server (2026-09-24: a pane header
    # briefly showed a test's "[0d] codex").
    "HERDR_ENV",
    "HERDR_PANE_ID",
    "HERDR_SOCKET_PATH",
)


# Diagnostics only. A suite that captures a child's stderr and asserts only on
# its stdout drops the child's explanation: on 2026-10-01/02 CI kept
# `reason=worker-route-validation-failed` but never the route guard's own
# reason. This hook, installed as `usercustomize` in each suite's private HOME,
# keeps the tail of every captured stderr of a child that exited non-zero, and
# the runner writes it beside a failing suite's own output. It patches
# `subprocess` only when that module is first imported and never changes what
# the caller receives. A process started with `python -I` or `-s`, or under
# another HOME, skips it.
#
# The same file also makes a suite's own `tempfile.TemporaryDirectory` end the
# detached helpers that work in the folder before removing it
# (utilities/detached_lifetime.py). A command a test ran leaves such a helper
# behind by design, and what it wrote during the removal (peer state, or the
# byte-code a launcher keeps under a reduced environment's state root) failed the
# test with `Directory not empty` until the retry passed (2026-12-17..23).
CHILD_STDERR_ENV = "HEARTING_TEST_CHILD_STDERR_DIR"
_CHILD_STDERR_LIMIT = 256 * 1024
_CHILD_STDERR_HOOK = """\
# Installed by tools/run-tests.py; see CHILD_STDERR_ENV there.
import os
import sys

_DIR = os.environ.get("HEARTING_TEST_CHILD_STDERR_DIR")
_SEEN = set()


def _keep(proc, err):
    if proc.returncode in (0, None) or not err:
        return
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    args = proc.args
    if not isinstance(args, (str, bytes)):
        args = " ".join(str(item) for item in args)
    record = (str(args)[:400], proc.returncode, err[-4000:].rstrip())
    if record in _SEEN:
        return
    _SEEN.add(record)
    path = os.path.join(_DIR, "%d.log" % os.getpid())
    try:
        if os.path.getsize(path) > 1048576:
            return
    except OSError:
        pass
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("--- rc=%s pid=%d: %s\\n%s\\n" % (
            record[1], os.getpid(), record[0], record[2]))


def _end_helpers(folder):
    global _LIFETIME
    if isinstance(_LIFETIME, str):
        import importlib.util
        spec = importlib.util.spec_from_file_location("_hearting_detached_lifetime", _LIFETIME)
        _LIFETIME = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_LIFETIME)
    _LIFETIME.end_with_folder(folder)


def _patch_tempfile(module):
    cleanup = module.TemporaryDirectory.cleanup

    def ending_cleanup(self):
        try:
            _end_helpers(self.name)
        except Exception:
            pass
        return cleanup(self)

    module.TemporaryDirectory.cleanup = ending_cleanup


def _patch_subprocess(module):
    communicate = module.Popen.communicate

    def keeping_communicate(self, *args, **kwargs):
        out, err = communicate(self, *args, **kwargs)
        try:
            _keep(self, err)
        except Exception:
            pass
        return out, err

    module.Popen.communicate = keeping_communicate


_PATCHES = {"subprocess": _patch_subprocess, "tempfile": _patch_tempfile}


class _OnImport:
    def find_spec(self, name, path=None, target=None):
        patch = _PATCHES.pop(name, None)
        if patch is None:
            return None
        if not _PATCHES:
            sys.meta_path.remove(self)
        from importlib.machinery import PathFinder
        spec = PathFinder.find_spec(name, path)
        loader = getattr(spec, "loader", None)
        if loader is None or not hasattr(loader, "exec_module"):
            return spec
        exec_module = loader.exec_module

        def exec_and_patch(module):
            exec_module(module)
            try:
                patch(module)
            except Exception:
                pass

        loader.exec_module = exec_and_patch
        return spec


if _DIR and os.path.isdir(_DIR):
    try:
        for _name in [name for name in _PATCHES if name in sys.modules]:
            _PATCHES.pop(_name)(sys.modules[_name])
        if _PATCHES:
            sys.meta_path.insert(0, _OnImport())
    except Exception:
        pass
"""


def _child_user_site(home: Path) -> Path:
    return (
        home / ".local" / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    )


def _install_user_yaml(private_site: Path) -> None:
    """Expose only PyYAML found in an enabled parent user site."""
    if site.ENABLE_USER_SITE is not True:
        return
    from importlib.machinery import PathFinder

    configured = site.getusersitepackages()
    candidates = configured if isinstance(configured, (list, tuple)) else [configured]
    for candidate in candidates:
        try:
            user_site = Path(candidate).expanduser().resolve(strict=True)
            package = user_site / "yaml"
            package_real = package.resolve(strict=True)
            spec = PathFinder.find_spec("yaml", [str(user_site)])
            origin = Path(spec.origin).resolve(strict=True) if spec and spec.origin else None
            if (not package.is_dir() or not package_real.is_relative_to(user_site)
                    or origin is None
                    or not origin.is_relative_to(package_real)):
                continue
        except (OSError, RuntimeError, TypeError, ValueError):
            continue

        private_site.mkdir(parents=True, exist_ok=True)
        destination = private_site / "yaml"
        if not destination.exists() and not destination.is_symlink():
            destination.symlink_to(package_real, target_is_directory=True)

        # Some installations also expose a top-level extension module. Link it
        # only when it is actually present in this same user site.
        try:
            extension = PathFinder.find_spec("_yaml", [str(user_site)])
            extension_origin = (
                Path(extension.origin).resolve(strict=True)
                if extension and extension.origin else None
            )
            if extension_origin is None or not extension_origin.is_relative_to(user_site):
                continue
            if extension.submodule_search_locations is not None:
                extension_package = extension_origin.parent.resolve(strict=True)
                if (not extension_package.is_dir()
                        or not extension_package.is_relative_to(user_site)):
                    continue
                extension_destination = private_site / "_yaml"
                if not extension_destination.exists() and not extension_destination.is_symlink():
                    extension_destination.symlink_to(extension_package, target_is_directory=True)
            else:
                extension_destination = private_site / extension_origin.name
                if not extension_destination.exists() and not extension_destination.is_symlink():
                    extension_destination.symlink_to(extension_origin)
        except (OSError, RuntimeError, TypeError, ValueError):
            pass
        return


def _install_child_stderr_hook(home: Path, directory: Path, pycache: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    site_packages = _child_user_site(home)
    site_packages.mkdir(parents=True, exist_ok=True)
    hook = site_packages / "usercustomize.py"
    lifetime = ROOT / "utilities" / "detached_lifetime.py"
    hook.write_text(f"_LIFETIME = {str(lifetime)!r}\n{_CHILD_STDERR_HOOK}", encoding="utf-8")
    # Compile once here: a suite that sets PYTHONDONTWRITEBYTECODE would
    # otherwise compile it in every Python process it starts. The cache path is
    # the suite's own prefix, not this runner's PYTHONPYCACHEPREFIX.
    py_compile.compile(
        str(hook),
        cfile=str(pycache.joinpath(*site_packages.absolute().parts[1:],
                                   f"usercustomize.{sys.implementation.cache_tag}.pyc")),
        doraise=False,
    )


def collect_child_stderr(
    env: dict[str, str], *, remove: bool = True, strict: bool = False,
) -> str:
    """Drain the hook's per-process logs for one suite attempt, newest last."""
    directory = env.get(CHILD_STDERR_ENV)
    if not directory:
        return ""
    if not os.path.isdir(directory):
        if strict:
            raise OSError(f"child-stderr directory is unavailable: {directory}")
        return ""
    logs = []
    for path in Path(directory).glob("*.log"):
        try:
            logs.append((path.stat().st_mtime_ns, path))
        except OSError:
            if strict:
                raise
            continue
    parts = []
    for _mtime, path in sorted(logs):
        try:
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
            if remove:
                path.unlink()
        except OSError:
            if strict:
                raise
            continue
    text = "".join(parts)
    if len(text) > _CHILD_STDERR_LIMIT:
        text = "[earlier child stderr truncated]\n" + text[-_CHILD_STDERR_LIMIT:]
    return text


def build_isolated_env(tmpdir: Path, repo_root: Path = ROOT) -> dict[str, str]:
    """The single owner of the isolation definition (Q4). No caller-ambient
    execution path exists anywhere in this runner; every subprocess gets an
    environment built by this function (or build_installed_layout_env, which
    layers on top of it) or by live-registry's explicit, declared exposure.
    """
    home = tmpdir / "home"
    xdg_state = tmpdir / "xdg-state"
    xdg_data = tmpdir / "xdg-data"
    xdg_cache = tmpdir / "xdg-cache"
    runner_tmp = tmpdir / "tmp"
    tidy_test_isolation = runner_tmp / "tidy-isolation"
    tmux_tmp = tmpdir / "tmux"
    for d in (home, xdg_state, xdg_data, xdg_cache, runner_tmp, tidy_test_isolation, tmux_tmp):
        d.mkdir(parents=True, exist_ok=True)

    env: dict[str, str] = {}
    for key in _PASSTHROUGH_ENV_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    # Bytecode goes to this run's own root and is removed with it: nothing is
    # written beside the sources, and a module is read from a checkout on a NAS
    # once per suite instead of once per process.
    pycache = tmpdir / "pycache"
    env["PYTHONPYCACHEPREFIX"] = str(pycache)
    # A suite runs as `python3 <suite>`, so sys.path[0] is the suite's own
    # directory; suites that import `tools.fleet...` need the checkout root
    # (seven of them failed on import in every CI run until 2026-10-02).
    env["PYTHONPATH"] = str(repo_root)
    # A suite that seals a cycle must not start the background workflow-group review.
    env["HEARTING_WORKFLOW_GROUP_REVIEW"] = "off"
    # ...nor the background campaign display-title job.
    env["HEARTING_CAMPAIGN_TITLE_AUTO"] = "off"
    # ...nor the framed route's advisory prior-art scan, which calls a real model.
    env["HEARTING_PRIOR_ART"] = "off"
    # Same for the memory exchange: no detached worker races the temp-dir cleanup;
    # the scheduler's own suite turns it back on.
    env["MEM_EXCHANGE_AUTO"] = "0"
    # ...nor the automatic change record a suite's Stop or prompt hook would start.
    env["HEARTING_AUTO_RECORD"] = "off"
    env["HOME"] = str(home)
    env["XDG_STATE_HOME"] = str(xdg_state)
    env["XDG_DATA_HOME"] = str(xdg_data)
    env["XDG_CACHE_HOME"] = str(xdg_cache)
    env["TMPDIR"] = str(runner_tmp)
    # Session-tidy tests create their own nested isolated roots. Keep those
    # beneath this suite's already-selected and registered temp root so the
    # tests work when the host's traditional /var/tmp is read-only.
    env["HEARTING_TIDY_TEST_ISOLATION_BASE"] = str(tidy_test_isolation)
    # tmux picks its socket from TMUX_TMPDIR (default /tmp), not TMPDIR, so a
    # suite that starts tmux would otherwise create sessions on the
    # developer's live default server and fire its plugins. TMUX/TMUX_PANE
    # stay unset like every other non-passthrough key.
    env["TMUX_TMPDIR"] = str(tmux_tmp)
    # Admission contract suites otherwise prefer the repository's canonical
    # artifact root. Full-suite verification must remain fixture-only.
    env["ARTIFACT_ADMISSION_TEST_ROOT"] = str(tmpdir / "artifact-admission")
    # The fresh HOME carries no safe.directory, so git refuses a checkout
    # owned by another uid (a shared NAS checkout) and every git call a suite
    # makes fails: git-using suites skipped or no-oped locally while CI, whose
    # checkout has the runner's own owner, ran them (2026-09-26: an unrun
    # campaign test reached main, and bytecode-cache-tolerance seeded nothing).
    # Trust exactly the checkout under test -- no ambient config leaks in.
    gitconfig = tmpdir / "gitconfig"
    gitconfig.write_text(f"[safe]\n\tdirectory = {repo_root}\n", encoding="utf-8")
    env["GIT_CONFIG_GLOBAL"] = str(gitconfig)
    # Dispatched workers run with GIT_OPTIONAL_LOCKS=0 (core/OPERATIONS.md), but
    # this env is rebuilt from scratch. Without it a suite descendant's `git
    # status` takes the optional index lock on the real checkout, and the
    # suite-end SIGKILL left a holderless index.lock that refused the worker's
    # next `git add` (2026-10-21, rt-0c8fb880abc841b7).
    env["GIT_OPTIONAL_LOCKS"] = "0"
    child_stderr = tmpdir / "child-stderr"
    _install_child_stderr_hook(home, child_stderr, pycache)
    # PyYAML is the sole dependency exposed from an enabled user site. The
    # parent site itself, its .pth files, and customization modules stay private.
    _install_user_yaml(_child_user_site(home))
    env[CHILD_STDERR_ENV] = str(child_stderr)
    # Every suite's first lines re-enter through direct_run() unless this is set.
    env[DIRECT_RUN_MARKER] = "1"
    # _EXPLICIT_UNSET_KEYS are simply omitted from `env` (env -i semantics: a
    # subprocess launched with this dict as its full environment never sees
    # them, regardless of what the caller's ambient shell has set).
    return env


# A suite started by hand (`python3 x.test.py`, `bash x.test.sh`) gets none of the
# above: its first lines check DIRECT_RUN_MARKER and otherwise exec
# `run-tests.py --direct-run <its own command>`, so it runs under the same
# isolation instead of the caller's HOME, state roots, herdr socket and tmux
# server (2026-11-11: three direct runs in one day reached the real HOME).
DIRECT_RUN_MARKER = "HEARTING_TEST_ISOLATED"
# Caller switches a suite reads to demand a stricter run (CI sets
# HEARTING_REQUIRE_PIDNS for dispatch_namespace_e2e). They name no path.
_DIRECT_RUN_PASSTHROUGH_PREFIX = "HEARTING_REQUIRE_"


def direct_run(command: list[str]) -> int:
    """Run one hand-started suite command under build_isolated_env().

    Every caller, whatever HOME or TMPDIR it exported, gets a fresh private root
    that is removed, with every process still using it, at exit. Nothing of the
    caller's environment reaches the suite beyond build_isolated_env()'s own
    passthrough and the HEARTING_REQUIRE_* switches: a suite that re-runs itself
    with a fixture HOME passes DIRECT_RUN_MARKER on, as every self-re-running
    suite does, and never comes back here (2026-11-12: a branch that kept a
    non-account HOME caller's env minus a list of keys let AGENT_RUNTIME_DIR and
    XDG_*_HOME through to real state).
    """
    if not command:
        print("usage: run-tests.py --direct-run <command...>", file=sys.stderr)
        return 2
    try:
        tmp = Path(tempfile.mkdtemp(prefix="hearting-direct-test-", dir=str(choose_suite_temp_parent())))
    except (OSError, SystemExit) as exc:
        print(f"direct-test-refused: no private test root could be made ({exc}); nothing was run",
              file=sys.stderr)
        return 2
    identity = register_fixture_root(tmp)
    try:
        env = build_isolated_env(tmp)
    except OSError as exc:
        cleanup_suite_tmp_root(tmp, expected_identity=identity)
        print(f"direct-test-refused: the private test root could not be prepared ({exc}); nothing was run",
              file=sys.stderr)
        return 2
    env.update({key: value for key, value in os.environ.items()
                if key.startswith(_DIRECT_RUN_PASSTHROUGH_PREFIX)})
    print(f"direct-test-isolated: HOME, state, tmux and temp under {tmp}, removed afterwards",
          file=sys.stderr)
    proc = subprocess.Popen(command, env=env, start_new_session=True)

    def forward(signum, _frame):
        try:
            os.killpg(proc.pid, signum)
        except OSError:
            pass

    previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        rc = proc.wait()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        cleanup_suite_tmp_root(tmp, expected_identity=identity)
    return rc if rc >= 0 else 128 - rc


def build_installed_layout_env(tmpdir: Path, install_prefix: Path) -> dict[str, str]:
    """Layer a simulated installed-release layout on top of the isolated env
    (Phase 4 / Step 4.2). Still no real $HOME exposure.
    """
    env = build_isolated_env(tmpdir)
    releases_dir = install_prefix / "home" / ".local" / "share" / "hearting" / "releases"
    release_dirs = sorted(releases_dir.glob("*")) if releases_dir.is_dir() else []
    # `installer.py install claude` (no bundled-release fixture set up) lands
    # the runtime pointer at <HOME>/.claude, with hooks/utilities/tools
    # symlinked from there -- the closest available "installed layout" shape
    # when no releases/<v> bundle exists in this fixture.
    agent_home = str(release_dirs[-1]) if release_dirs else str(install_prefix / "home" / ".claude")
    env["AGENT_HOME"] = agent_home
    env["XDG_DATA_HOME"] = str(install_prefix / "home" / ".local" / "share")
    env["XDG_STATE_HOME"] = str(install_prefix / "home" / ".local" / "state")
    return env


def build_ci_like_env(tmpdir: Path, repo_root: Path) -> dict[str, str]:
    """Layer a GitHub-runner-shaped environment on top of the isolated env
    (diagnostic/reproduction profile only, not used as the CI default). Same
    single-owner pattern as build_installed_layout_env: everything starts
    from build_isolated_env() and this function only adds to it.
    """
    env = build_isolated_env(tmpdir, repo_root)
    env["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    home = Path(env["HOME"])
    for d in (home / ".local" / "bin", home / ".local" / "share", home / ".local" / "state"):
        d.mkdir(parents=True, exist_ok=True)
    runner_temp = home / "work" / "_temp"
    runner_temp.mkdir(parents=True, exist_ok=True)
    env["RUNNER_TEMP"] = str(runner_temp)
    env["HEARTING_ENV_LAYOUT"] = "github-runner"
    return env


# ---------------------------------------------------------------------------
# Environment fingerprint (MA-W1-011)
# ---------------------------------------------------------------------------

# A closed, declared probe list rather than "every binary on PATH". The full
# name set is ~2100 entries here, dominated by system packages, so one
# `apt upgrade` would change the hash and mark every baseline row foreign.
# These are the names the corpus actually shells out to, plus the shells.
FINGERPRINT_PROBE_BINARIES = (
    "bash", "bwrap", "claude", "codex", "ffmpeg", "gh", "git", "jq", "lsof",
    "node", "npm", "npx", "opencode", "python3", "sh", "sudo",
)


def fingerprint_inputs(env: dict[str, str], profile: str) -> dict:
    """The four declared fingerprint axes.

    Deliberately excluded: absolute paths, nproc, git/python versions, host
    name, timestamps. Any of those makes the fingerprint a host identity, every
    row foreign, and the baseline contract dead. --jobs and nproc are recorded
    in the report header instead, where they inform timing analysis without
    invalidating verdicts.
    """
    path = env.get("PATH", "")
    directories = [d for d in path.split(os.pathsep) if d]
    probes = {}
    for name in FINGERPRINT_PROBE_BINARIES:
        probes[name] = any(os.access(os.path.join(d, name), os.X_OK) for d in directories)
    if profile == "ci-like":
        layout = "github-runner"
    elif profile == "installed-layout":
        layout = "installed-release"
    else:
        layout = "synthetic"
    sandbox = "none"
    if env.get("HEARTING_REQUIRE_PIDNS") == "1":
        sandbox = "pidns"
    elif shutil.which("bwrap", path=env.get("PATH", "")):
        sandbox = "bwrap"
    return {
        "probes": probes,
        "sandbox": sandbox,
        "home_layout": layout,
        "os_family": f"{os.uname().sysname.lower()}-{'glibc' if sys.platform == 'linux' else 'unknown'}",
    }


def environment_fingerprint(env: dict[str, str], profile: str) -> str:
    payload = json.dumps(fingerprint_inputs(env, profile), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def baseline_row_applicable(row: dict, current_fingerprint: str) -> bool:
    """Whether a baseline row may be applied under the current fingerprint.

    An empty fingerprint means "unknown" and keeps the pre-fingerprint contract,
    so rows recorded before this column existed behave exactly as before.
    """
    recorded = (row.get("fingerprint") or "").strip()
    return recorded == "" or recorded == current_fingerprint


TEMP_PARENT_UNPROVEN_EXIT = 70


def resolve_git_executable() -> str | None:
    """Resolve the git binary explicitly. ``env={}`` on the probe means PATH
    lookup would silently depend on the exec default, so a non-standard Git
    install must be named rather than guessed."""
    configured = os.environ.get("RUN_TESTS_GIT")
    if configured:
        return configured if os.access(configured, os.X_OK) else None
    found = shutil.which("git")
    if found:
        return found
    for fallback in ("/usr/bin/git", "/usr/local/bin/git", "/bin/git"):
        if os.access(fallback, os.X_OK):
            return fallback
    return None


def store_checkout_file_times(root: Path) -> None:
    """Let one `git status` store the checkout's file times before the suites start.

    Git trusts a file's stored time only when it is older than the index, in
    whole seconds. A fresh checkout writes both within the same second or so,
    and suites run with GIT_OPTIONAL_LOCKS=0, which never stores the answer:
    each `git status` they start opened 3398 files again instead of 29
    (0.053 s against 0.014 s, 2026-12-23). Best effort: a failure costs time only.
    """
    git_exe = resolve_git_executable()
    if git_exe is None:
        return
    try:
        subprocess.run(
            [git_exe, "-C", str(root), "status", "--porcelain"],
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "1"}, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def probe_git_containment(git_exe: str, candidate: Path) -> str:
    """Classify one candidate: "outside" (proven non-repository), "inside"
    (a real worktree), or "uncertain". Only a Git error that literally says
    "not a git repository" proves "outside"; every other failure -- missing
    binary, permission error, a broken or non-standard Git -- is uncertain
    and must never be read as a safe candidate."""
    try:
        probe = subprocess.run(
            [git_exe, "-C", str(candidate), "rev-parse", "--show-toplevel"],
            env={}, capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "uncertain"
    if probe.returncode == 0:
        return "inside" if probe.stdout.strip() else "uncertain"
    stderr = (probe.stderr or "").lower()
    if "not a git repository" in stderr or "not a git repo" in stderr:
        return "outside"
    return "uncertain"


def choose_suite_temp_parent() -> Path:
    """Choose a writable temp parent proven to sit outside every Git worktree."""
    candidates: list[Path] = []
    configured = os.environ.get("RUN_TESTS_TMP_ROOT")
    if configured:
        candidates.append(Path(configured))
    candidates.extend((Path("/var/tmp"), Path(tempfile.gettempdir())))
    git_exe = resolve_git_executable()
    if git_exe is None:
        print("temp-root-unproven: no usable git executable to probe candidates",
              file=sys.stderr)
        raise SystemExit(TEMP_PARENT_UNPROVEN_EXIT)
    rejected: list[str] = []
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            writable = os.access(candidate, os.W_OK)
        except OSError as exc:
            rejected.append(f"{candidate}: unusable ({exc.__class__.__name__})")
            continue
        if not writable:
            rejected.append(f"{candidate}: not writable")
            continue
        verdict = probe_git_containment(git_exe, candidate)
        if verdict == "outside":
            return candidate
        rejected.append(f"{candidate}: {verdict}")
    print("temp-root-inside-git-tree: no candidate proven outside a Git worktree; "
          + "; ".join(rejected), file=sys.stderr)
    raise SystemExit(TEMP_PARENT_UNPROVEN_EXIT)


_INSTALLED_LAYOUT_LOCK = threading.Lock()
_INSTALLED_LAYOUT_CACHE: dict[str, object] = {}


def get_installed_layout_prefix() -> Path | None:
    """Build (once, cached) a simulated install prefix using the repo's own
    install entry point. Returns None if fixture construction fails, in
    which case the caller must hard-fail the whole installed-layout profile
    (no silent skip).
    """
    with _INSTALLED_LAYOUT_LOCK:
        cached = _INSTALLED_LAYOUT_CACHE.get("prefix")
        if cached is not None:
            return cached  # type: ignore[return-value]
        tmp = Path(tempfile.mkdtemp(prefix="w1-installed-layout-", dir=str(choose_suite_temp_parent())))
        identity = register_fixture_root(tmp)
        _INSTALLED_LAYOUT_CACHE["prefix"] = tmp
        _INSTALLED_LAYOUT_CACHE["identity"] = identity
        env = build_isolated_env(tmp / "build-env")
        installer = ROOT / "tools" / "install" / "installer.py"
        if not installer.exists():
            cleanup_installed_layout()
            return None
        install_home = tmp / "home"
        install_home.mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(install_home)
        try:
            result = subprocess.run(
                [sys.executable, str(installer), "install", "claude", "--scope", "global", "--yes", "--json"],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=300,
            )
        except Exception:
            cleanup_installed_layout()
            return None
        try:
            payload = json.loads(result.stdout or "{}")
        except Exception:
            cleanup_installed_layout()
            return None
        if any(not c.get("ok", True) for c in payload.get("checks", [])):
            cleanup_installed_layout()
            return None
        return tmp


def cleanup_installed_layout() -> None:
    """Retire the shared fixture after every suite and diagnostic consumer exits."""
    with _INSTALLED_LAYOUT_LOCK:
        prefix = _INSTALLED_LAYOUT_CACHE.pop("prefix", None)
        identity = _INSTALLED_LAYOUT_CACHE.pop("identity", None)
    if prefix is not None:
        cleanup_suite_tmp_root(prefix, expected_identity=identity)


atexit.register(cleanup_installed_layout)


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


class SuiteResult:
    __slots__ = (
        "relpath",
        "returncode",
        "timed_out",
        "stdout",
        "stderr",
        "duration_s",
        "profile",
        "failing_test_ids",
        "tests_run",
        "tests_skipped",
        "tests_progress",
        "child_stderr",
        "run_deadline",
    )

    def __init__(self, relpath, returncode, timed_out, stdout, stderr, duration_s, profile):
        self.relpath = relpath
        self.returncode = returncode
        self.timed_out = timed_out
        self.stdout = stdout
        self.stderr = stderr
        self.duration_s = duration_s
        self.profile = profile
        self.failing_test_ids = extract_failing_test_ids(stdout, stderr)
        self.tests_run, self.tests_skipped, self.tests_progress = extract_unittest_counts(stdout, stderr)
        self.child_stderr = ""
        # "not-started" or "stopped" when the --deadline run budget, not this
        # suite's own --timeout, ended the attempt; "" otherwise.
        self.run_deadline = ""

    @property
    def passed(self) -> bool:
        return self.returncode == 0 and not self.timed_out


_UNITTEST_RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
_UNITTEST_SKIPPED_RE = re.compile(r"^OK \(.*?\bskipped=(\d+)", re.MULTILINE)
# unittest's one-character-per-result line just above the dashes ("s." = one skip, one pass).
_UNITTEST_PROGRESS_RE = re.compile(r"^([.sxuFE]+)\n-{70}\nRan \d+ tests? in ", re.MULTILINE)


def extract_unittest_counts(stdout: str, stderr: str) -> tuple[int, int, str | None]:
    """``(tests run, skip events, progress line)`` read from a unittest summary.

    ``(0, 0, None)`` when absent. Skip events are what ``OK (skipped=K)`` counts: one per skipped
    test, per skipped ``subTest`` and per ``setUpClass``/``setUpModule`` skip, so it is not a count
    of tests. The progress line is ``None`` when the run was verbose or not unittest's.

    unittest writes its summary to stderr, so stdout is read only when stderr carries none: a test
    that prints another run's summary (a child's output) to stdout no longer stands for the file's.
    """
    text = stderr if _UNITTEST_RAN_RE.search(stderr or "") else "\n".join((stderr or "", stdout or ""))
    ran = _UNITTEST_RAN_RE.findall(text)
    skipped = _UNITTEST_SKIPPED_RE.findall(text)
    progress = _UNITTEST_PROGRESS_RE.findall(text)
    return (int(ran[-1]) if ran else 0, int(skipped[-1]) if skipped else 0,
            progress[-1] if progress else None)


def whole_file_skipped(result: "SuiteResult") -> bool:
    """True when a passing unittest file ran no assertion because everything was skipped.

    ``Ran 0`` with a skip is a ``setUpClass``/``setUpModule`` skip (a missing node/npm); equal counts
    are a file whose every test skipped. Unequal counts mean a ``subTest`` skipped beside real work,
    so the file is a PASS. When unittest's progress line is there, any result other than ``s`` in it
    (a pass, an expected failure) also means work ran, which separates a skipped class from a passed
    test in another class even when the two counts happen to be equal. Limit: with no progress line
    (verbose output), or one cut by a line a test printed to stderr, that coincidence reads as a skip,
    and a ``subTest`` that passes inside a test that never fails leaves no mark in the line, so the
    counts alone decide.
    """
    if not result.tests_skipped:
        return False
    if result.tests_progress is not None and set(result.tests_progress) != {"s"}:
        return False
    return result.tests_run == 0 or result.tests_skipped == result.tests_run


_UNITTEST_FAIL_RE = re.compile(r"^(FAIL|ERROR):\s+(\S+)\s+\(([\w.]+)\)", re.MULTILINE)


def failure_signature(result: SuiteResult) -> str:
    """Return a stable, compact signature for the first concrete failure."""
    text = "\n".join((result.stderr or "", result.stdout or ""))
    patterns = [
        re.compile(r"^\s*(?:[\w.]+\.)?(?:[A-Za-z_]\w*)(?:Error|Exception):\s+.+$", re.MULTILINE),
        re.compile(r"^\s*reason=[^\s].*$", re.MULTILINE),
        re.compile(r"^\s*(?:ERROR|FAIL):\s+.+$", re.MULTILINE),
    ]
    line = ""
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            line = match.group(0).strip()
            break
    if not line:
        line = last_nonempty_line(text)
    line = re.sub(r"\s+", " ", line)
    line = re.sub(r"/(?:tmp|var/tmp)/[^ ]+", "<TMP>", line)
    return f"{classify_kind(result)}:{line}" if line else classify_kind(result)


def extract_failing_test_kinds(stdout: str, stderr: str) -> dict[str, str]:
    """Keep each unittest row's FAIL/ERROR kind, including mixed suites."""
    kinds: dict[str, str] = {}
    for blob in (stdout, stderr):
        for match in _UNITTEST_FAIL_RE.finditer(blob or ""):
            method, qualname = match.group(2), match.group(3)
            parts = qualname.split(".")
            cls = parts[-2] if len(parts) >= 2 else parts[-1]
            test_id = f"{cls}.{method}"
            kind = "error" if match.group(1) == "ERROR" else "assertion"
            if kinds.get(test_id) != "error":
                kinds[test_id] = kind
    return kinds


def extract_failing_test_ids(stdout: str, stderr: str) -> list[str]:
    return sorted(extract_failing_test_kinds(stdout, stderr))


def test_failure_kind(result: SuiteResult, test_id: str) -> str:
    # A suite-wide timeout still wins. Whole-file rows retain the aggregate
    # kind; named rows use their own reporter header, not a peer's exception.
    if not result.timed_out and test_id != "-":
        kind = extract_failing_test_kinds(result.stdout, result.stderr).get(test_id)
        if kind:
            return kind
    return classify_kind(result)


LIVE_STATE_ROOT = Path(os.path.expanduser("~")) / ".local" / "state" / "hearting"
_LIVE_SAMPLER_INTERVAL = 0.2
_LIVE_SAMPLER_MAX_SAMPLES = 6000  # bounded: interval * cap (1200 s) is well past any --timeout in practice

# Per-suite live-state paths a sampler positively attributed to that suite's
# own process-group lineage, keyed by suite relpath. Populated only with
# positive evidence -- a suite the sampler could not observe (no /proc, join
# did not finish in time) contributes nothing here and its writes fall back
# to the unattributed/foreign classification in the leak sweep (see
# `_GLOBAL_FD_OBSERVATIONS` below), never promoted to an owned leak by
# absence of evidence.
_OWNED_LIVE_PATHS_BY_SUITE: dict[str, set[str]] = {}
_OWNED_LIVE_PATHS_LOCK = threading.Lock()

# Every PGID this run has ever spawned for a suite attempt (main pass and
# retries), mapped to the suite relpath it was spawned for. The whole-run
# sampler below uses this to tell a genuinely external process apart from one
# of this run's own suite children that the per-suite sampler simply missed,
# and to keep a declared live-registry suite's own write exempt even when the
# only evidence came from the whole-run sampler rather than the per-suite one.
_ALL_RUN_PGIDS: set[int] = set()
_RUN_PGID_SUITE: dict[int, str] = {}
_ALL_RUN_PGIDS_LOCK = threading.Lock()
# Groups of suites still running, for a runner that is itself told to stop.
_LIVE_SUITE_PGIDS: set[int] = set()


def _stop_on_signal(signum, _frame):
    """A stopped runner (e.g. its verification lease timed out) ends its running
    suites first, so the `finally` cleanup below can reap their fixtures."""
    own = os.getpgid(0)
    with _ALL_RUN_PGIDS_LOCK:
        live = set(_LIVE_SUITE_PGIDS)
    for pgid in live:
        if pgid != own:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
    raise SystemExit(128 + signum)

# Whole-run positive-evidence map: live-state path -> set of PGIDs a
# sampler has actually observed holding it open at some point during the
# entire run (not just one suite's lifetime). A path with no entry here was
# never observed open by anyone and gets the conservative
# LIVE-STATE-UNATTRIBUTED verdict rather than the non-fatal foreign advisory
# -- LIVE-STATE-OBSERVED-FOREIGN is reserved for a path this map shows was
# held open by a PGID this run never spawned.
_GLOBAL_FD_OBSERVATIONS: dict[str, set[int]] = {}
_GLOBAL_FD_OBSERVATIONS_LOCK = threading.Lock()


def _sample_all_live_state_fd_holders(
    stop_event: threading.Event, observations: dict[str, set[int]], lock: threading.Lock
) -> None:
    """Whole-run daemon sampler: unlike `_sample_pgid_live_state_writes`
    (scoped to one suite's own PGID), this walks every PID in /proc for the
    entire run and records which PGID(s) it saw holding each live-state path
    open. This is the only basis for treating a write as positively foreign
    instead of merely unattributed.
    """
    live_prefix = str(LIVE_STATE_ROOT) + os.sep
    samples = 0
    max_samples = _LIVE_SAMPLER_MAX_SAMPLES * 20  # whole-run scope, not one suite's
    while not stop_event.is_set() and samples < max_samples:
        try:
            proc_entries = os.listdir("/proc")
        except OSError:
            proc_entries = []
        for entry in proc_entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            fd_dir = f"/proc/{pid}/fd"
            try:
                fd_names = os.listdir(fd_dir)
            except OSError:
                continue
            pgid: int | None = None
            for fd_name in fd_names:
                try:
                    target = os.readlink(f"{fd_dir}/{fd_name}")
                except OSError:
                    continue
                if not target.startswith(live_prefix):
                    continue
                if pgid is None:
                    try:
                        pgid = os.getpgid(pid)
                    except OSError:
                        break
                with lock:
                    observations.setdefault(target, set()).add(pgid)
        samples += 1
        stop_event.wait(_LIVE_SAMPLER_INTERVAL)

# Fixture roots the runner itself constructs (per-profile env tmpdirs,
# simulated install prefixes). OR'd into "owned" so a fixture root that
# happens to land under LIVE_STATE_ROOT is never misclassified as a foreign
# write from someone else's concurrent session.
_FIXTURE_ROOTS: list[str] = []
_FIXTURE_ROOTS_LOCK = threading.Lock()
_FIXTURE_ROOT_IDENTITIES: dict[str, tuple[int, int, int] | None] = {}
_FIXTURE_PROCESS_IDENTITIES: dict[str, dict[int, str]] = {}
_FIXTURE_PROCESS_IDENTITIES_LOCK = threading.Lock()


def _root_identity(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def register_fixture_root(path: Path) -> tuple[int, int, int] | None:
    identity = _root_identity(path)
    key = str(path)
    with _FIXTURE_ROOTS_LOCK:
        _FIXTURE_ROOTS.append(key)
        _FIXTURE_ROOT_IDENTITIES[key] = identity
    with _FIXTURE_PROCESS_IDENTITIES_LOCK:
        _FIXTURE_PROCESS_IDENTITIES.setdefault(key, {})
    return identity


def _remember_fixture_process(root: str, pid: int, start_ticks: str) -> None:
    with _FIXTURE_PROCESS_IDENTITIES_LOCK:
        _FIXTURE_PROCESS_IDENTITIES.setdefault(root, {})[pid] = start_ticks


def _fixture_roots_for_environment(env: dict[str, str]) -> list[str]:
    values = [env.get(key) for key in (CHILD_STDERR_ENV, "HOME", "TMPDIR", "AGENT_HOME",
                                      "XDG_DATA_HOME", "XDG_STATE_HOME")]
    candidates = [Path(os.path.abspath(value)) for value in values if value]
    with _FIXTURE_ROOTS_LOCK:
        roots = tuple(_FIXTURE_ROOT_IDENTITIES)
    return [
        root for root in roots
        if any(Path(root) == candidate or Path(root) in candidate.parents for candidate in candidates)
    ]


def _remember_process_group(
    pgid: int, roots: Iterable[str], owner_pid: int | None = None,
) -> None:
    roots = tuple(roots)
    try:
        entries = os.listdir("/proc")
    except OSError:
        return
    records: dict[int, tuple[str, int, int, str]] = {}
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
            state = fields[0].decode()
            parent_pid = int(fields[1])
            process_group = int(fields[2])
            start_ticks = fields[19].decode()
        except (OSError, IndexError, ValueError):
            continue
        records[pid] = state, parent_pid, process_group, start_ticks

    with _FIXTURE_PROCESS_IDENTITIES_LOCK:
        previous = {root: dict(_FIXTURE_PROCESS_IDENTITIES.get(root, {})) for root in roots}
    for root in roots:
        marker = os.fsencode(root)
        owned = {
            pid: ticks for pid, ticks in previous[root].items()
            if pid in records and records[pid][0] != "Z" and records[pid][3] == ticks
        }
        if owner_pid in records and records[owner_pid][0] != "Z":
            owned[owner_pid] = records[owner_pid][3]
        changed = True
        while changed:
            changed = False
            for pid, (state, parent_pid, process_group, ticks) in records.items():
                if state == "Z" or owned.get(pid) == ticks:
                    continue
                parent_owned = parent_pid in owned and records.get(parent_pid, ("", 0, 0, ""))[3] == owned[parent_pid]
                marked = False
                if not parent_owned and process_group == pgid:
                    marked, _readable = _process_carries_marker(
                        Path("/proc") / str(pid), marker
                    )
                if parent_owned or marked:
                    owned[pid] = ticks
                    changed = True
        for pid, ticks in owned.items():
            _remember_fixture_process(root, pid, ticks)


def _pids_in_process_group(pgid: int) -> list[int]:
    pids = []
    try:
        proc_entries = os.listdir("/proc")
    except OSError:
        return pids
    for entry in proc_entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            if os.getpgid(pid) == pgid:
                pids.append(pid)
        except OSError:
            continue
    return pids


def _sample_pgid_live_state_writes(
    pgid: int, stop_event: threading.Event, collected: set[str], lock: threading.Lock,
    fixture_roots: Iterable[str] = (), owner_pid: int | None = None,
) -> None:
    """Bounded daemon sampler: poll /proc for open-fd targets under
    LIVE_STATE_ROOT belonging to any process in ``pgid``. Runs until
    ``stop_event`` fires or the sample cap is reached, whichever is first.
    """
    live_prefix = str(LIVE_STATE_ROOT) + os.sep
    samples = 0
    while not stop_event.is_set() and samples < _LIVE_SAMPLER_MAX_SAMPLES:
        pids = _pids_in_process_group(pgid)
        if fixture_roots:
            _remember_process_group(pgid, fixture_roots, owner_pid)
        for pid in pids:
            fd_dir = f"/proc/{pid}/fd"
            try:
                fd_names = os.listdir(fd_dir)
            except OSError:
                continue
            for fd_name in fd_names:
                try:
                    target = os.readlink(f"{fd_dir}/{fd_name}")
                except OSError:
                    continue
                if target.startswith(live_prefix):
                    with lock:
                        collected.add(target)
        samples += 1
        stop_event.wait(_LIVE_SAMPLER_INTERVAL)


def _suite_progress(event: str, relpath: str, profile: str, **fields) -> None:
    record = {"event": event, "profile": profile, "suite": relpath}
    record.update(fields)
    print(json.dumps(record, sort_keys=True, separators=(",", ":")), flush=True)


def run_suite(suite: Path, root: Path, env: dict[str, str], profile: str, timeout: int) -> SuiteResult:
    relpath = suite_relpath(root, suite)
    if suite.name.endswith(".sh"):
        cmd = ["bash", str(suite)]
    else:
        cmd = [sys.executable, str(suite)]
    started_monotonic = time.monotonic()
    remaining = _deadline_remaining()
    if remaining is not None and remaining <= 0:
        _suite_progress("suite_not_started", relpath, profile, result=RUN_DEADLINE_KIND, duration_s=0.0)
        return deadline_not_started_result(relpath, profile)
    attempt_timeout = timeout if remaining is None else min(float(timeout), remaining)
    _suite_progress("suite_start", relpath, profile)
    timed_out = False
    run_deadline = ""
    # start_new_session=True makes the child the leader of its own process
    # group. That ordering matters: killpg() is only ever called after this
    # guarantee, because killing the runner's own group would kill the runner.
    # communicate(timeout=...) is kept as-is (hand-rolling capture invites a
    # pipe deadlock on large output); only the timeout path adds the group kill.
    proc = subprocess.Popen(
        cmd,
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    stop_event = threading.Event()
    sample_lock = threading.Lock()
    collected: set[str] = set()
    sampler_thread: threading.Thread | None = None
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None
    fixture_roots = _fixture_roots_for_environment(env)
    if pgid is not None:
        with _ALL_RUN_PGIDS_LOCK:
            _ALL_RUN_PGIDS.add(pgid)
            _RUN_PGID_SUITE[pgid] = relpath
            _LIVE_SUITE_PGIDS.add(pgid)
        if fixture_roots:
            _remember_process_group(pgid, fixture_roots, proc.pid)
    if pgid is not None and os.path.isdir("/proc"):
        sampler_thread = threading.Thread(
            target=_sample_pgid_live_state_writes,
            args=(pgid, stop_event, collected, sample_lock, fixture_roots, proc.pid),
            daemon=True,
        )
        sampler_thread.start()
    try:
        try:
            out, err = proc.communicate(timeout=attempt_timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            rc = 124
            out, err = reap_process_group(proc)
            if attempt_timeout < timeout:
                err = (err or "") + DEADLINE_STOPPED
                run_deadline = "stopped"
    finally:
        if pgid is not None:
            with _ALL_RUN_PGIDS_LOCK:
                _LIVE_SUITE_PGIDS.discard(pgid)
        stop_event.set()
        if sampler_thread is not None:
            sampler_thread.join(timeout=2.0)
        with sample_lock:
            snapshot = set(collected)
        if snapshot:
            with _OWNED_LIVE_PATHS_LOCK:
                _OWNED_LIVE_PATHS_BY_SUITE.setdefault(relpath, set()).update(snapshot)
    duration = time.monotonic() - started_monotonic
    result = SuiteResult(relpath, rc, timed_out, out, err, duration, profile)
    result.run_deadline = run_deadline
    _suite_progress(
        "suite_timeout" if timed_out else "suite_end",
        relpath,
        profile,
        result=(RUN_DEADLINE_KIND if run_deadline else "timeout") if timed_out
        else "pass" if result.passed else "fail",
        duration_s=round(duration, 3),
    )
    return result


def run_suite_with_scratch(
    suite: Path, root: Path, env: dict[str, str], profile: str, timeout: int,
    tmp_root: Path, identity: tuple[int, int, int] | None,
):
    try:
        result = run_suite(suite, root, env, profile, timeout)
    except BaseException:
        def consume_child_stderr(child_stderr: str) -> None:
            print("suite-fixture-child-stderr-after-interruption:", file=sys.stderr)
            sys.stderr.write(child_stderr)
            if not child_stderr.endswith("\n"):
                sys.stderr.write("\n")
            sys.stderr.flush()

        try:
            finalize_suite_attempt(
                None, env, tmp_root, identity,
                child_stderr_consumer=consume_child_stderr,
            )
        except BaseException as cleanup_exc:
            # A cleanup failure must not replace the exception that interrupted
            # the suite. The common finalizer leaves uncertain roots in place.
            try:
                print(
                    f"suite-fixture-scratch-preserved: reason=interrupted-finalization-error "
                    f"root={tmp_root} detail={cleanup_exc}",
                    file=sys.stderr,
                )
            except BaseException:
                pass
        raise
    if isinstance(result, SuiteResult):
        return finalize_suite_attempt(result, env, tmp_root, identity)
    cleanup_suite_tmp_root(tmp_root, expected_identity=identity)
    return result


def reap_process_group(proc: subprocess.Popen) -> tuple[str, str]:
    """Terminate a timed-out suite together with every descendant it left
    behind. A timed-out suite's supervisor or fake-server daemon otherwise
    survives the runner and pollutes the host (P3).

    Only safe because run_suite() started the child with
    start_new_session=True, so getpgid(child) is the child's own group and
    never the runner's.
    """
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None
    if pgid is not None and pgid != os.getpgid(0):
        for sig, grace in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
            try:
                os.killpg(pgid, sig)
            except OSError:
                break
            try:
                proc.wait(timeout=grace)
                break
            except subprocess.TimeoutExpired:
                continue
    else:  # pragma: no cover - defensive; the group guarantee should hold
        proc.kill()
    try:
        out, err = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = "", ""
    return out or "", err or ""


def _read_proc_identity(pid: int) -> tuple[str, str] | None:
    fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
    return fields[0].decode(), fields[19].decode()


def _process_carries_marker(base: Path, marker: bytes) -> tuple[bool, bool]:
    readable = False
    for source in ("cmdline", "environ"):
        try:
            data = (base / source).read_bytes()
            readable = True
        except FileNotFoundError:
            continue
        except OSError:
            continue
        if marker in data:
            return True, True
    try:
        cwd = os.fsencode(os.readlink(base / "cwd"))
        readable = True
    except FileNotFoundError:
        pass
    except OSError:
        pass
    else:
        if marker in cwd:
            return True, True
    # A fixture binary can live under the temp root while its argv, environment
    # and cwd name nothing there (a managed daemon started by its copied binary).
    try:
        exe = os.fsencode(os.readlink(base / "exe"))
        readable = True
    except FileNotFoundError:
        pass
    except OSError:
        pass
    else:
        if marker in exe:
            return True, True
    return False, readable


# Commands of the fixture processes a suite left running, reaped at its end, keyed
# by the suite's temp root. A suite that starts detached helpers without stopping
# them keeps them burning CPU for the rest of its run; the summary names it.
_REAPED_COMMANDS: dict[str, list[str]] = {}
_REAPED_SUMMARY: list[str] = []
_REAPED_LOCK = threading.Lock()


def _process_command_name(pid: int) -> str:
    """The script or program a process runs, by base name; "?" when unreadable."""
    try:
        argv = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return "?"
    argv = [os.fsdecode(part) for part in argv if part]
    if not argv:
        return "?"
    program = os.path.basename(argv[0])
    if re.fullmatch(r"python[0-9.]*|(ba|da)?sh|node", program):
        script = next((part for part in argv[1:] if not part.startswith("-")), "")
        if script and argv[argv.index(script) - 1] not in ("-c", "-m"):
            return os.path.basename(script)
    return program


def reap_suite_tmp_processes(tmp_root: Path, *, timeout: float = 5.0) -> list[int] | None:
    """Reap marked or previously observed processes without broad UID vetoes.

    Unknown state blocks cleanup only for a PID/start identity already
    observed in this fixture's process group, or for a process carrying its
    private marker. ``None`` is reserved for an unreadable proc directory.
    """
    root_key = str(tmp_root)
    marker = os.fsencode(root_key)
    own_pid = os.getpid()
    with _FIXTURE_PROCESS_IDENTITIES_LOCK:
        observed = dict(_FIXTURE_PROCESS_IDENTITIES.get(root_key, {}))
    killed: dict[int, str] = {}
    unresolved: dict[int, str] = {}
    deadline = time.monotonic() + timeout

    for _ in range(2):
        try:
            proc_entries = os.listdir("/proc")
        except OSError:
            return None
        present = {int(name) for name in proc_entries if name.isdigit()}
        candidates = present | set(observed)
        newly_killed: dict[int, str] = {}
        for pid in candidates:
            if pid == own_pid:
                continue
            prior_ticks = observed.get(pid)
            base = Path("/proc") / str(pid)
            try:
                state, ticks = _read_proc_identity(pid)
            except FileNotFoundError:
                unresolved.pop(pid, None)
                continue
            except (OSError, IndexError, UnicodeDecodeError):
                if prior_ticks is not None:
                    unresolved[pid] = "observed-process-state-unreadable"
                continue
            if state == "Z":
                unresolved.pop(pid, None)
                continue
            previously_owned = prior_ticks == ticks
            if prior_ticks is not None and not previously_owned:
                observed.pop(pid, None)
                unresolved.pop(pid, None)
            if previously_owned:
                owned = True
            else:
                carries_root, _readable = _process_carries_marker(base, marker)
                owned = carries_root
            if not owned:
                continue
            unresolved.pop(pid, None)
            try:
                current = _read_proc_identity(pid)
                if current is None or current[1] != ticks or current[0] == "Z":
                    unresolved.pop(pid, None)
                    continue
                # Kill only the process carrying this marker or its observed
                # PID/start identity. A shared process group may have bystanders.
                name = _process_command_name(pid)
                os.kill(pid, signal.SIGKILL)
                with _REAPED_LOCK:
                    _REAPED_COMMANDS.setdefault(root_key, []).append(name)
                newly_killed[pid] = ticks
                unresolved.pop(pid, None)
            except ProcessLookupError:
                unresolved.pop(pid, None)
                continue
            except (OSError, IndexError, UnicodeDecodeError):
                unresolved[pid] = "owned-process-signal-or-stat-unreadable"

        if not newly_killed:
            break
        killed.update(newly_killed)
        pending: dict[int, str] = dict(killed)
        while time.monotonic() < deadline:
            pending: dict[int, str] = {}
            for pid, ticks in killed.items():
                try:
                    state, current_ticks = _read_proc_identity(pid)
                except FileNotFoundError:
                    unresolved.pop(pid, None)
                    continue
                except (OSError, IndexError, UnicodeDecodeError):
                    if pid in present:
                        unresolved[pid] = "owned-process-settlement-unreadable"
                    pending[pid] = ticks
                    continue
                if current_ticks != ticks or state == "Z":
                    unresolved.pop(pid, None)
                    continue
                pending[pid] = ticks
            if not pending:
                break
            time.sleep(.01)
        else:
            unresolved.update((pid, "owned-process-still-live") for pid in pending)
            break
        if not newly_killed:
            break

    if unresolved:
        print(
            f"suite-fixture-processes-unresolved: {sorted(unresolved.items())} root={tmp_root}",
            file=sys.stderr,
        )
    return sorted(unresolved)


def _remove_exact_suite_tmp_root(tmp_root: Path, identity: tuple[int, int, int] | None) -> bool:
    try:
        current = _root_identity(tmp_root)
        if current is None:
            if not tmp_root.is_symlink() and not tmp_root.exists():
                return True
            raise OSError("root identity could not be read")
        if identity is None or current != identity or current[2] != stat.S_IFDIR:
            print(
                f"suite-fixture-scratch-preserved: root-identity-changed root={tmp_root} "
                f"expected={identity} current={current}",
                file=sys.stderr,
            )
            return False
        shutil.rmtree(tmp_root)
    except FileNotFoundError:
        return True
    except OSError as exc:
        print(f"suite-fixture-scratch-preserved: removal-failed root={tmp_root} reason={exc}", file=sys.stderr)
        return False
    with _FIXTURE_PROCESS_IDENTITIES_LOCK:
        _FIXTURE_PROCESS_IDENTITIES.pop(str(tmp_root), None)
    return True


def cleanup_suite_tmp_root(
    tmp_root: Path, *, expected_identity: tuple[int, int, int] | None = None,
    timeout: float = 5.0,
) -> bool:
    """Remove only the created root after owned helpers reach a known boundary."""
    root_key = str(tmp_root)
    if expected_identity is None:
        with _FIXTURE_ROOTS_LOCK:
            expected_identity = _FIXTURE_ROOT_IDENTITIES.get(root_key)
    current = _root_identity(tmp_root)
    if current is None:
        if not tmp_root.is_symlink() and not tmp_root.exists():
            return True
        print(f"suite-fixture-scratch-preserved: root-identity-unreadable root={tmp_root}", file=sys.stderr)
        return False
    if expected_identity is None or current != expected_identity or current[2] != stat.S_IFDIR:
        print(
            f"suite-fixture-scratch-preserved: root-identity-changed root={tmp_root} "
            f"expected={expected_identity} current={current}",
            file=sys.stderr,
        )
        return False
    try:
        survivors = reap_suite_tmp_processes(tmp_root, timeout=timeout)
    except Exception as exc:
        print(
            f"suite-fixture-scratch-preserved: reason=process-state-error "
            f"root={tmp_root} detail={exc}",
            file=sys.stderr,
        )
        return False
    if survivors is None:
        print(f"suite-fixture-scratch-preserved: process-state-unreadable root={tmp_root}", file=sys.stderr)
        return False
    if survivors:
        print(
            f"suite-fixture-scratch-preserved: reason=owned-process-live-or-unreadable "
            f"pids={survivors} root={tmp_root}",
            file=sys.stderr,
        )
        return False
    return _remove_exact_suite_tmp_root(tmp_root, expected_identity)


def finalize_suite_attempt(
    result: SuiteResult | None, env: dict[str, str], tmp_root: Path,
    identity: tuple[int, int, int] | None,
    *, child_stderr_consumer: Callable[[str], None] | None = None,
) -> SuiteResult | None:
    """Settle owned helpers, preserve their final stderr, then retire scratch."""
    current = _root_identity(tmp_root)
    if identity is None or current != identity or current[2] != stat.S_IFDIR:
        print(
            f"suite-fixture-scratch-preserved: reason=root-identity-changed root={tmp_root} "
            f"expected={identity} current={current}",
            file=sys.stderr,
        )
        return result
    try:
        survivors = reap_suite_tmp_processes(tmp_root)
    except Exception as exc:
        survivors = None
        print(
            f"suite-fixture-process-state-error: root={tmp_root} detail={exc}",
            file=sys.stderr,
        )
    with _REAPED_LOCK:
        reaped = _REAPED_COMMANDS.pop(str(tmp_root), [])
        if reaped and result is not None:
            _REAPED_SUMMARY.append(
                f"fixture-processes-reaped: {result.relpath} count={len(reaped)} "
                f"commands={','.join(sorted(set(reaped)))}")
    output_error = None
    output_error_reason = "child-stderr-unreadable"
    try:
        child_stderr = collect_child_stderr(env, remove=False, strict=True)
    except OSError as exc:
        child_stderr = ""
        output_error = exc
    if result is not None and not result.passed and child_stderr:
        combined = (result.child_stderr or "") + child_stderr
        if len(combined) > _CHILD_STDERR_LIMIT:
            combined = "[earlier child stderr truncated]\n" + combined[-_CHILD_STDERR_LIMIT:]
        result.child_stderr = combined
    elif result is None and child_stderr:
        if child_stderr_consumer is None:
            output_error = OSError("interrupted child stderr has no diagnostic consumer")
            output_error_reason = "child-stderr-consumer-unavailable"
        else:
            try:
                child_stderr_consumer(child_stderr)
            except BaseException as exc:
                output_error = exc
                output_error_reason = "child-stderr-consumer-failed"
    if survivors is None:
        print(f"suite-fixture-scratch-preserved: process-state-unreadable root={tmp_root}", file=sys.stderr)
    elif survivors:
        print(
            f"suite-fixture-scratch-preserved: reason=owned-process-live-or-unreadable "
            f"pids={survivors} root={tmp_root}",
            file=sys.stderr,
        )
    elif output_error is not None:
        print(
            f"suite-fixture-scratch-preserved: reason={output_error_reason} "
            f"root={tmp_root} detail={output_error}",
            file=sys.stderr,
        )
    else:
        _remove_exact_suite_tmp_root(tmp_root, identity)
    return result


def last_nonempty_line(text: str) -> str:
    for line in reversed((text or "").splitlines()):
        stripped = line.strip()
        if stripped:
            return re.sub(r"\s+", " ", stripped)
    return ""


def classify_kind(result: SuiteResult) -> str:
    if result.run_deadline:
        return RUN_DEADLINE_KIND
    if result.timed_out:
        return "timeout"
    captured = "\n".join((result.stderr or "", result.stdout or ""))
    if re.search(r"(command not found|No such file or directory).*\b(binary|executable)?\b", captured, re.IGNORECASE) or \
       re.search(r": command not found$", last_nonempty_line(captured)):
        return "missing-binary"
    # unittest ends both failures and errors with the word "FAILED".  That
    # summary word alone carries no failure kind: ERROR headers/errors=N mean
    # the test did not complete normally, while FAIL headers/failures=N and an
    # AssertionError identify a completed assertion failure.  Error wins for a
    # mixed run so a runner/setup error cannot hide behind a peer assertion.
    if re.search(r"^ERROR:\s+", captured, re.MULTILINE) or re.search(
        r"\bFAILED\s*\([^)]*\berrors?=\d+", captured
    ):
        return "error"
    if "AssertionError" in captured or re.search(
        r"^FAIL:\s+", captured, re.MULTILINE
    ) or re.search(r"\bFAILED\s*\([^)]*\bfailures?=\d+", captured):
        return "assertion"
    if re.search(r"(Traceback|ImportError|ModuleNotFoundError|SyntaxError|CollectionError)", captured):
        return "error"
    return "exit-nonzero"


# ---------------------------------------------------------------------------
# Baseline TSV (known-failure contract)
# ---------------------------------------------------------------------------


class BaselineError(Exception):
    pass


def _read_tsv(path: Path, columns: list[str]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    if not path.exists():
        return rows
    header_seen = False
    with path.open(encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            cols = line.split("\t")
            if not header_seen:
                header_seen = True
                if cols != columns:
                    raise BaselineError(
                        f"{path}:{lineno}: expected header {columns}, got {cols}"
                    )
                continue
            if len(cols) != len(columns):
                raise BaselineError(f"{path}:{lineno}: expected {len(columns)} columns, got {len(cols)}")
            rows.append(dict(zip(columns, cols)))
    return rows


def select_baseline_row(rows: list[dict[str, str]], current_fingerprint: str) -> dict[str, str]:
    """Pick the one row that applies under ``current_fingerprint`` when a
    (suite, test) key carries several fingerprint-scoped rows: exact match,
    then the unscoped (empty fingerprint) row, then the first row -- which the
    downstream applicability check will treat as foreign."""

    current = (current_fingerprint or "").strip()
    for row in rows:
        if (row.get("fingerprint") or "").strip() == current and current:
            return row
    for row in rows:
        if not (row.get("fingerprint") or "").strip():
            return row
    return rows[0]


def load_baseline(path: Path, current_fingerprint: str = "") -> dict[tuple[str, str], dict[str, str]]:
    rows = _read_tsv(path, BASELINE_COLUMNS)
    by_key: dict[tuple[str, str], dict[str, str]] = {}
    rows_by_key: dict[tuple[str, str], list[dict[str, str]]] = {}
    by_suite_test_ids: dict[str, set[str]] = {}
    for row in rows:
        suite_path, test_id = row["suite_path"], row["test_id"]
        if "*" in suite_path or "*" in test_id:
            raise BaselineError(f"wildcard not allowed: {suite_path} / {test_id}")
        if test_id != "-" and not re.match(r"^\w+\.\w+$", test_id):
            raise BaselineError(f"invalid test_id (must be '-' or Class.test_method): {test_id}")
        if not row["defect_id"]:
            raise BaselineError(f"empty defect_id for {suite_path} / {test_id}")
        if not DATE_RE.match(row["review_by"]):
            raise BaselineError(f"review_by must be YYYY-MM-DD: {row['review_by']!r} for {suite_path}")
        if row["expected_failure_kind"] not in EXPECTED_FAILURE_KINDS:
            raise BaselineError(f"expected_failure_kind not in closed vocabulary: {row['expected_failure_kind']!r}")
        key = (suite_path, test_id)
        # One row per (suite, test) *per environment*: several rows may share
        # a key only when every one of them carries a distinct, non-empty
        # fingerprint (the same test can fail with a different kind on the
        # CI runner than on the maintainer host, 2026-08-30). A repeated
        # fingerprint -- or a second unscoped row -- is still a duplicate.
        siblings = rows_by_key.setdefault(key, [])
        fp = (row.get("fingerprint") or "").strip()
        if any(((r.get("fingerprint") or "").strip() == fp) for r in siblings):
            raise BaselineError(f"duplicate row: {suite_path} / {test_id}")
        if siblings and (not fp or any(not (r.get("fingerprint") or "").strip() for r in siblings)):
            raise BaselineError(
                f"duplicate row: {suite_path} / {test_id} (fingerprint-scoped rows may not mix with an unscoped row)"
            )
        siblings.append(row)
        by_suite_test_ids.setdefault(suite_path, set()).add(test_id)

    for suite_path, ids in by_suite_test_ids.items():
        if "-" in ids and len(ids) > 1:
            raise BaselineError(f"ambiguous rows: {suite_path} has both '-' and specific test_id rows")
    for key, siblings in rows_by_key.items():
        by_key[key] = select_baseline_row(siblings, current_fingerprint)
    return by_key


def load_isolation_tsv(path: Path) -> dict[str, dict[str, str]]:
    rows = _read_tsv(path, ISOLATION_COLUMNS)
    by_suite: dict[str, dict[str, str]] = {}
    for row in rows:
        if row["needs"] not in ("installed-layout", "live-registry"):
            raise BaselineError(f"needs must be installed-layout|live-registry: {row['needs']!r}")
        if row["suite_path"] in by_suite:
            raise BaselineError(f"duplicate isolation row: {row['suite_path']}")
        by_suite[row["suite_path"]] = row
    return by_suite


def is_expired(review_by: str, today: str) -> bool:
    return review_by < today


# ---------------------------------------------------------------------------
# Verdicts
# ---------------------------------------------------------------------------

HARD_FAIL_VERDICTS = {
    "XPASS",
    "STALE",
    "EXPIRED",
    "KIND-MISMATCH",
    "FAIL",
    "TIMEOUT",
    "ERROR",
    "UNDECLARED-ISOLATION-OPTOUT",
    "ISOLATION-OPTOUT-UNNEEDED",
}


class Verdict:
    def __init__(self, suite_path, test_id, verdict, detail="", kind=None):
        self.suite_path = suite_path
        self.test_id = test_id
        self.verdict = verdict
        self.detail = detail
        # Report kind when it differs from the suite result's own kind (an
        # aggregate row whose first attempt passed); None keeps the default.
        self.kind = kind


def retry_aggregate_deadline(relpath: str, attempts, detail: str) -> "Verdict | None":
    """Shared rule for every retry aggregate: a run-deadline cut wins.

    An attempt the run budget stopped or never started did not finish, so a
    pass on another attempt (earlier or later) cannot turn the aggregate into
    success. Each aggregate path calls this before its own success rule.
    """
    cut = [attempt.run_deadline for attempt in attempts if attempt.run_deadline]
    if not cut:
        return None
    return Verdict(relpath, "-", "TIMEOUT",
                   detail=f"{detail}; run-deadline={','.join(cut)}",
                   kind=RUN_DEADLINE_KIND)


def classify_result(
    result: SuiteResult,
    baseline: dict[tuple[str, str], dict[str, str]],
    today: str,
    fingerprint: str = "",
) -> list[Verdict]:
    """Classify a single suite execution into one or more per-test verdicts.

    Fingerprint handling (MA-W1-011) is a row *applicability filter*, never a
    verdict that preempts the failure paths. A foreign row simply cannot be
    applied, so a failing suite matched only by foreign rows is treated exactly
    as if it had no baseline row at all: an unlisted FAIL. BASELINE-FOREIGN is
    produced only where the suite passed, replacing XPASS with a held verdict.
    That asymmetry is the whole point -- the fingerprint must never be able to
    turn a real failure green.
    """
    suite_path = result.relpath
    verdicts: list[Verdict] = []

    if result.run_deadline:
        # The run budget ended this attempt, not the suite: no baseline row
        # applies, and the run must not pass on a suite it did not finish.
        return [Verdict(suite_path, "-", "TIMEOUT",
                        detail=f"run-deadline={result.run_deadline}",
                        kind=RUN_DEADLINE_KIND)]

    all_whole_file = baseline.get((suite_path, "-"))
    all_specific = {
        test_id: row for (sp, test_id), row in baseline.items() if sp == suite_path and test_id != "-"
    }
    applicable = (lambda row: row is not None and baseline_row_applicable(row, fingerprint))
    whole_file_entry = all_whole_file if applicable(all_whole_file) else None
    specific_entries = {
        test_id: row for test_id, row in all_specific.items() if applicable(row)
    }
    foreign_whole_file = all_whole_file is not None and whole_file_entry is None
    foreign_specific = {
        test_id for test_id, row in all_specific.items() if test_id not in specific_entries
    }

    if result.passed:
        # Suite passed outright. Any baseline entry for this suite is now
        # stale/unneeded — the list only shrinks (owner addendum / plan R4-Q3).
        # A row recorded under a different environment cannot support that
        # judgement, so it is held rather than reported as an unexpected pass.
        if whole_file_entry is not None:
            verdicts.append(Verdict(suite_path, "-", "XPASS"))
        elif foreign_whole_file:
            verdicts.append(Verdict(suite_path, "-", "BASELINE-FOREIGN",
                                    detail="baseline row recorded under another environment"))
        for test_id, row in specific_entries.items():
            verdicts.append(Verdict(suite_path, test_id, "XPASS"))
        for test_id in sorted(foreign_specific):
            verdicts.append(Verdict(suite_path, test_id, "BASELINE-FOREIGN",
                                    detail="baseline row recorded under another environment"))
        if not verdicts:
            # A file whose every test was skipped (a missing node/npm, say) ran
            # nothing: it is not a PASS, though it does not fail the run.
            if whole_file_skipped(result):
                verdicts.append(Verdict(suite_path, "-", "SKIPPED",
                                        detail=f"skip-events={result.tests_skipped} tests-run={result.tests_run}"))
            else:
                verdicts.append(Verdict(suite_path, "-", "PASS"))
        return verdicts

    # Suite failed (nonzero exit or timeout).
    kind = classify_kind(result)
    failing_ids = result.failing_test_ids

    if not failing_ids:
        # Whole-file granularity only (sh suite, collection error, or a
        # reporter format run_suite() cannot parse).
        row = whole_file_entry
        if row is None:
            # A foreign row is diagnostically different from no row at all --
            # same FAIL verdict, but --seed-baseline reads this token to propose
            # a row stamped with the current fingerprint.
            suffix = " (baseline-foreign)" if foreign_whole_file else ""
            if specific_entries or foreign_specific:
                # baseline expects specific tests but we only observed a
                # whole-file failure signature: unlisted at whole-file grain.
                verdicts.append(Verdict(suite_path, "-", "FAIL",
                                        detail="unlisted whole-file failure" + suffix))
            else:
                verdicts.append(Verdict(suite_path, "-", "FAIL",
                                        detail="unlisted failure" + suffix))
            return verdicts
        if is_expired(row["review_by"], today):
            verdicts.append(Verdict(suite_path, "-", "EXPIRED"))
            return verdicts
        if row["expected_failure_kind"] != kind:
            verdicts.append(
                Verdict(suite_path, "-", "KIND-MISMATCH", detail=f"expected={row['expected_failure_kind']} actual={kind}")
            )
            return verdicts
        verdicts.append(Verdict(suite_path, "-", "KNOWN-FAIL"))
        return verdicts

    # Per-test failure ids available.
    for test_id in failing_ids:
        kind = test_failure_kind(result, test_id)
        row = specific_entries.get(test_id) or whole_file_entry
        if row is None:
            was_foreign = test_id in foreign_specific or foreign_whole_file
            verdicts.append(Verdict(
                suite_path, test_id, "FAIL",
                detail="unlisted failure" + (" (baseline-foreign)" if was_foreign else ""),
            ))
            continue
        if is_expired(row["review_by"], today):
            verdicts.append(Verdict(suite_path, test_id, "EXPIRED"))
            continue
        if row["expected_failure_kind"] != kind:
            verdicts.append(
                Verdict(suite_path, test_id, "KIND-MISMATCH", detail=f"expected={row['expected_failure_kind']} actual={kind}")
            )
            continue
        verdicts.append(Verdict(suite_path, test_id, "KNOWN-FAIL"))
    return verdicts


# ---------------------------------------------------------------------------
# Leak sweep
# ---------------------------------------------------------------------------


def live_state_snapshot() -> set[str]:
    live_root = Path(os.path.expanduser("~")) / ".local" / "state" / "hearting"
    if not live_root.is_dir():
        return set()
    out: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(live_root, followlinks=False):
        for name in filenames:
            out.add(str(Path(dirpath) / name))
    return out


# ---------------------------------------------------------------------------
# Report I/O
# ---------------------------------------------------------------------------

REPORT_COLUMNS = [
    "suite_path",
    "test_id",
    "verdict",
    "kind",
    "isolation_profile",
    "duration_s",
    "detail",
]


def write_report(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        fh.write("# tools/run-tests.py report\n")
        fh.write("\t".join(REPORT_COLUMNS) + "\n")
        for row in rows:
            fh.write("\t".join(str(row.get(c, "")) for c in REPORT_COLUMNS) + "\n")


DIAGNOSTIC_INDEX_COLUMNS = [
    "suite_path",
    "attempt",
    "returncode",
    "timed_out",
    "kind",
    "isolation_profile",
    "duration_s",
    "stdout_path",
    "stderr_path",
]


def _write_diagnostic_text(directory_fd: int, name: str, text: str) -> None:
    # Open relative to a pinned directory; reject symlinks and special/hardlinked
    # files before truncation. O_NONBLOCK also prevents a planted FIFO hanging CI.
    fd = os.open(
        name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600, dir_fd=directory_fd,
    )
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"diagnostic is not a private regular file: {name}")
        os.ftruncate(fd, 0)
        with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as handle:
            handle.write(text)
    finally:
        os.close(fd)


def write_failure_diagnostics(
    path: Path, results_by_suite: dict[str, list[SuiteResult]]
) -> tuple[int, int]:
    """Persist every attempt for suites with at least one failed attempt.

    A digest-prefixed directory keeps arbitrary suite names from becoming
    paths while the index retains the exact repository-relative name.  Passing
    retries are intentionally retained beside their failed peer: without them
    a flaky aggregate cannot be reconstructed from the CI artifact.
    """
    path.mkdir(parents=True, exist_ok=True)
    root_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    rows: list[dict[str, str]] = []
    failing_suites = 0
    try:
        for suite_path in sorted(results_by_suite):
            attempts = results_by_suite[suite_path]
            if not any(not attempt.passed for attempt in attempts):
                continue
            failing_suites += 1
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(suite_path).name)[:80]
            digest = hashlib.sha256(suite_path.encode("utf-8")).hexdigest()[:12]
            suite_name = f"{digest}-{safe_name or 'suite'}"
            try:
                os.mkdir(suite_name, mode=0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
            suite_fd = os.open(
                suite_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=root_fd,
            )
            try:
                for attempt_number, result in enumerate(attempts, start=1):
                    prefix = f"attempt-{attempt_number:03d}"
                    stdout_name = f"{prefix}.stdout.txt"
                    stderr_name = f"{prefix}.stderr.txt"
                    _write_diagnostic_text(suite_fd, stdout_name, result.stdout or "")
                    _write_diagnostic_text(suite_fd, stderr_name, result.stderr or "")
                    child_stderr = getattr(result, "child_stderr", "")
                    if child_stderr:
                        _write_diagnostic_text(
                            suite_fd, f"{prefix}.child-stderr.txt", child_stderr
                        )
                    rows.append(
                        {
                            "suite_path": suite_path,
                            "attempt": str(attempt_number),
                            "returncode": str(result.returncode),
                            "timed_out": "1" if result.timed_out else "0",
                            "kind": classify_kind(result) if not result.passed else "",
                            "isolation_profile": result.profile,
                            "duration_s": f"{result.duration_s:.2f}",
                            "stdout_path": f"{suite_name}/{stdout_name}",
                            "stderr_path": f"{suite_name}/{stderr_name}",
                        }
                    )
            finally:
                os.close(suite_fd)
        index_text = "\t".join(DIAGNOSTIC_INDEX_COLUMNS) + "\n"
        index_text += "".join(
            "\t".join(row[column] for column in DIAGNOSTIC_INDEX_COLUMNS) + "\n"
            for row in rows
        )
        _write_diagnostic_text(root_fd, "index.tsv", index_text)
    finally:
        os.close(root_fd)
    return failing_suites, len(rows)


SEED_VERDICTS = {"FAIL", "TIMEOUT", "ERROR", "EXPIRED", "KIND-MISMATCH"}


def _same_baseline_target(a: Path, b: Path) -> bool:
    """True when ``a`` and ``b`` name the same file, including a hardlink
    alias with a different name that resolve()-equality alone would miss."""
    try:
        return a.samefile(b)
    except OSError:
        return a.resolve() == b.resolve()


def write_seed_baseline(path: Path, rows: list[dict[str, str]], fingerprint: str, today: str) -> int:
    """Write a *proposed* baseline stamped with the current fingerprint.

    This is an artifact for a human to review, never an automatic replacement
    for the repository baseline: seeding a failure into the baseline is exactly
    the move that hides a real defect, so the decision stays with a person.
    """
    review_by = f"{int(today[:4]) + 1}{today[4:]}"
    proposed = []
    for row in rows:
        if row.get("verdict") not in SEED_VERDICTS:
            continue
        if row.get("kind") == RUN_DEADLINE_KIND:
            # A spent run budget is not a suite failure to propose.
            continue
        proposed.append({
            "suite_path": row["suite_path"],
            "test_id": row.get("test_id") or "-",
            "expected_failure_kind": row.get("kind") or "assertion",
            "isolation_profile": row.get("isolation_profile") or "isolated",
            "reason": f"seed: {row.get('detail', '')}".strip()[:400] or "seed: observed failure",
            "defect_id": "SEED-REVIEW",
            "review_by": review_by,
            "fingerprint": fingerprint,
        })
    with path.open("w", encoding="utf-8") as fh:
        fh.write(f"# proposed baseline rows observed under fingerprint={fingerprint}\n")
        fh.write("# review before adopting: a seeded row silences a real failure\n")
        fh.write("\t".join(BASELINE_COLUMNS) + "\n")
        for row in proposed:
            fh.write("\t".join(row[c] for c in BASELINE_COLUMNS) + "\n")
    return len(proposed)


def read_report(path: Path) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    header_seen = False
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            cols = line.split("\t")
            if not header_seen:
                header_seen = True
                if cols != REPORT_COLUMNS:
                    raise BaselineError(
                        f"{path}:{lineno}: expected header {REPORT_COLUMNS}, got {cols}"
                    )
                continue
            if len(cols) != len(REPORT_COLUMNS):
                continue
            rows.append(dict(zip(REPORT_COLUMNS, cols)))
    return rows


# ---------------------------------------------------------------------------
# --compare-baseline
# ---------------------------------------------------------------------------


def compare_baseline(base_report: Path, head_report: Path) -> int:
    base_rows = read_report(base_report)
    head_rows = read_report(head_report)

    def failing_keys(rows):
        keys = set()
        for row in rows:
            if row["verdict"] not in ("PASS", "SKIPPED", "KNOWN-FAIL", "FLAKY-KNOWN-FAIL"):
                keys.add((row["suite_path"], row["test_id"]))
            elif row["verdict"] in ("KNOWN-FAIL", "FLAKY-KNOWN-FAIL"):
                # A known-fail in a --report-only run still represents an
                # observed failure at that point in history.
                keys.add((row["suite_path"], row["test_id"]))
        return keys

    base_fail = failing_keys(base_rows)
    head_fail = failing_keys(head_rows)

    pre_existing = sorted(base_fail & head_fail)
    regression = sorted(head_fail - base_fail)
    fixed = sorted(base_fail - head_fail)

    out = {
        "pre_existing": [{"suite_path": s, "test_id": t} for s, t in pre_existing],
        "regression": [{"suite_path": s, "test_id": t} for s, t in regression],
        "fixed": [{"suite_path": s, "test_id": t} for s, t in fixed],
    }
    print(json.dumps(out, sort_keys=True))
    return 1 if regression else 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Sharding (--shard / --suite-list / --verify-shards)
# ---------------------------------------------------------------------------

DURATION_COLUMNS = ["suite_path", "duration_s"]
DEFAULT_SHARD_WEIGHT_S = 1.0
CENSUS_MANIFEST = "census-suite-list.tsv"
SHARD_DIR_RE = re.compile(r"^run-tests-report-shard-(\d+)-of-(\d+)(?:-attempt-(\d+))?$")
SHARD_HEADER_RE = re.compile(r"^# shard=(?:(\d+)/(\d+)|all)$")
# Report rows that name a suite without being that suite's own verdict.
NON_VERDICT_ROWS = frozenset({"STALE", "UNDECLARED-ISOLATION-OPTOUT", "ISOLATION-OPTOUT-UNNEEDED"})


def parse_shard(spec: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d+)/(\d+)", spec)
    if not m:
        raise ValueError(f"--shard must look like I/N, got {spec!r}")
    index, count = int(m.group(1)), int(m.group(2))
    if count < 1 or not 1 <= index <= count:
        raise ValueError(f"--shard needs 1 <= I <= N, got {spec!r}")
    return index, count


def shard_usage_errors(args: argparse.Namespace) -> list[str]:
    if not args.shard:
        return []
    if len(args.shard) > 1:
        return ["--shard may be given only once"]
    try:
        parse_shard(args.shard[0])
    except ValueError as exc:
        return [str(exc)]
    return []


def load_durations(path: Path) -> dict[str, float]:
    if not path.is_file():
        raise BaselineError(f"{path}: duration table not found")
    durations: dict[str, float] = {}
    header_seen = False
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            cols = line.split("\t")
            if not header_seen:
                header_seen = True
                if cols != DURATION_COLUMNS:
                    raise BaselineError(f"{path}:{lineno}: expected header {DURATION_COLUMNS}, got {cols}")
                continue
            if len(cols) != len(DURATION_COLUMNS):
                raise BaselineError(f"{path}:{lineno}: expected {len(DURATION_COLUMNS)} columns, got {len(cols)}")
            suite_path, raw = cols
            try:
                value = float(raw)
            except ValueError:
                raise BaselineError(f"{path}:{lineno}: duration_s {raw!r} is not a number") from None
            if not 0 <= value < float("inf"):
                raise BaselineError(f"{path}:{lineno}: duration_s {raw!r} must be finite and non-negative")
            if suite_path in durations:
                raise BaselineError(f"{path}:{lineno}: duplicate row for {suite_path}")
            durations[suite_path] = value
    if not header_seen:
        raise BaselineError(f"{path}: missing header {DURATION_COLUMNS}")
    return durations


def collapse_replicated_report_durations(rows: Iterable[dict[str, str]]) -> dict[str, float]:
    """Collapse replicated suite rows only when their observed duration agrees.

    Full-run report rows carry the suite result's first execution duration while
    verdicts may aggregate retries. The report schema does not expose per-attempt
    duration or attempt identity, so a conflicting duplicate is ambiguous and is
    never averaged, maximized, or selected by row order.
    """
    durations: dict[str, float] = {}
    for row in rows:
        suite = row.get("suite_path", "").strip()
        raw = row.get("duration_s", "").strip()
        if not suite:
            raise BaselineError("report duration row has an empty suite_path")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise BaselineError(f"report duration for {suite} is not numeric: {raw!r}") from None
        if not math.isfinite(value) or value < 0:
            raise BaselineError(f"report duration for {suite} must be finite and non-negative")
        previous = durations.get(suite)
        if previous is not None and previous != value:
            raise BaselineError(
                f"ambiguous duplicate duration for {suite}: {previous:g} vs {value:g}; "
                "report schema has no attempt identity"
            )
        durations[suite] = value
    return durations


def shard_weights(relpaths: list[str], durations: dict[str, float], jobs: int = 1) -> dict[str, float]:
    """Suite-seconds per suite. A SERIAL_SUITES member runs after the parallel
    batch with every other slot idle, so it costs ``jobs`` slots for its whole
    duration and weighs ``jobs`` times as much."""
    known = sorted(durations[r] for r in relpaths if r in durations)
    if known:
        mid = len(known) // 2
        fallback = known[mid] if len(known) % 2 else (known[mid - 1] + known[mid]) / 2
    else:
        fallback = DEFAULT_SHARD_WEIGHT_S
    return {r: durations.get(r, fallback) * (max(1, jobs) if r in SERIAL_SUITES else 1)
            for r in relpaths}


def partition_shards(relpaths: list[str], durations: dict[str, float], count: int,
                     jobs: int = 1) -> list[list[str]]:
    """Greedy longest-first split. The input is only the sorted suite paths,
    the committed table and the job count, so every runner computes the same
    shards."""
    weights = shard_weights(relpaths, durations, jobs)
    shards: list[list[str]] = [[] for _ in range(count)]
    totals = [0.0] * count
    for rel in sorted(relpaths, key=lambda r: (-weights[r], r)):
        target = min(range(count), key=lambda i: (totals[i], i))
        shards[target].append(rel)
        totals[target] += weights[rel]
    return [sorted(shard) for shard in shards]


def write_suite_list(path: Path, label: str, relpaths: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        fh.write(f"# shard={label}\n")
        fh.write("suite_path\n")
        for rel in sorted(relpaths):
            fh.write(rel + "\n")


def read_suite_list(path: Path) -> tuple[str, list[str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) < 2 or not SHARD_HEADER_RE.match(lines[0]) or lines[1] != "suite_path":
        raise BaselineError(f"{path}: not a suite manifest (expected '# shard=' and 'suite_path' lines)")
    return lines[0][len("# shard="):], [line for line in lines[2:] if line]


def verify_shards(directory: Path) -> int:
    """Select each shard's latest numeric attempt (legacy ranks as zero), then
    require an exact census partition and each suite's own report verdict.
    Selection is independent of report validity/verdict and never edits inputs.
    """
    problems: list[str] = []
    try:
        label, census = read_suite_list(directory / CENSUS_MANIFEST)
    except (OSError, BaselineError) as exc:
        print(f"verify-shards: {exc}", file=sys.stderr)
        return 1
    if label != "all":
        problems.append(f"{CENSUS_MANIFEST}: expected '# shard=all', got '# shard={label}'")
    census_set = set(census)
    if len(census_set) != len(census):
        problems.append(f"{CENSUS_MANIFEST}: repeats a suite path")

    # Select before reading payloads: an incomplete latest attempt must fail,
    # never fall back to an older PASS. Keep count in the key so disagreement
    # cannot disappear when the same shard index appears with different counts.
    latest: dict[tuple[int, int], tuple[int, Path]] = {}
    seen_attempts: dict[tuple[int, int, int], Path] = {}
    for candidate in sorted(directory.iterdir()):
        match = SHARD_DIR_RE.match(candidate.name)
        if not candidate.is_dir() or not match:
            continue
        index, count = int(match.group(1)), int(match.group(2))
        attempt = int(match.group(3) or 0)
        identity = (index, count)
        key = (index, count, attempt)
        if key in seen_attempts:
            problems.append(
                f"shard {index}/{count} attempt {attempt} appears twice "
                f"({seen_attempts[key].name}, {candidate.name})"
            )
            continue
        seen_attempts[key] = candidate
        if identity not in latest or attempt > latest[identity][0]:
            latest[identity] = (attempt, candidate)

    counts: set[int] = set()
    seen_index: dict[int, str] = {}
    assigned: dict[str, list[int]] = {}
    report_missing: list[str] = []
    report_extra: list[str] = []
    for (dir_index, dir_count), (attempt, shard_dir) in sorted(latest.items()):
        attempt_label = attempt if SHARD_DIR_RE.match(shard_dir.name).group(3) is not None else "legacy"
        print(f"selected shard={dir_index}/{dir_count} attempt={attempt_label} directory={shard_dir.name}")
        try:
            shard_label, suites = read_suite_list(shard_dir / "suite-list.tsv")
        except (OSError, BaselineError) as exc:
            problems.append(f"{shard_dir.name}: {exc}")
            continue
        m = SHARD_HEADER_RE.match(f"# shard={shard_label}")
        if shard_label == "all" or (int(m.group(1)), int(m.group(2))) != (dir_index, dir_count):
            problems.append(f"{shard_dir.name}: manifest says '# shard={shard_label}'")
            continue
        counts.add(dir_count)
        if dir_index in seen_index:
            problems.append(f"shard {dir_index} appears twice ({seen_index[dir_index]}, {shard_dir.name})")
        seen_index[dir_index] = shard_dir.name
        for rel in suites:
            assigned.setdefault(rel, []).append(dir_index)
        try:
            rows = read_report(shard_dir / "run-tests-report.tsv")
        except (OSError, BaselineError) as exc:
            problems.append(f"{shard_dir.name}: run-tests-report.tsv unreadable: {exc}")
            continue
        judged = {row["suite_path"] for row in rows if row["verdict"] not in NON_VERDICT_ROWS}
        report_missing += [f"{rel} (shard {dir_index})" for rel in sorted(set(suites) - judged)]
        report_extra += [f"{rel} (shard {dir_index})" for rel in sorted(judged - set(suites))]

    if len(counts) > 1:
        problems.append(f"manifests disagree on the shard count: {sorted(counts)}")
    total = min(counts) if len(counts) == 1 else 0
    if total and sorted(seen_index) != list(range(1, total + 1)):
        problems.append(f"shard numbers {sorted(seen_index)} are not exactly 1..{total}")
    if not latest:
        problems.append(f"no run-tests-report-shard-I-of-N directory under {directory}")

    missing = sorted(census_set - set(assigned))
    extra = sorted(set(assigned) - census_set)
    duplicate = sorted(rel for rel, owners in assigned.items() if len(owners) > 1)
    if missing or duplicate or extra or report_missing or report_extra:
        problems.append("suite coverage differs from the census")
    print(
        f"census={len(census_set)} assigned={len(assigned)} shards={len(seen_index)}/{total} "
        f"missing={len(missing)} duplicate={len(duplicate)} extra={len(extra)} "
        f"report-missing={len(report_missing)} report-extra={len(report_extra)}"
    )
    for title, items in (("missing", missing), ("duplicate", duplicate), ("extra", extra),
                         ("report-missing", report_missing), ("report-extra", report_extra)):
        for item in items[:25]:
            print(f"{title}: {item}")
        if len(items) > 25:
            print(f"{title}: ... {len(items) - 25} more")
    for problem in problems:
        print(f"verify-shards: {problem}", file=sys.stderr)
    return 1 if problems else 0


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--census", action="store_true")
    p.add_argument("--select", action="append", default=[])
    p.add_argument("--exclude", action="append", default=[])
    p.add_argument(
        "--changed", nargs="?", const=CHANGED_DEFAULT_BASE, default=None, metavar="BASE",
        help="run only the tests that touch the files changed since the merge-base of BASE "
             f"(default {CHANGED_DEFAULT_BASE}) and HEAD, uncommitted and untracked files "
             "included: a changed test, and a test beside a changed file named after it "
             "(x.py -> x.test.py, x.<case>.test.sh, test_x.py, also in a tests/ folder; "
             "'-' and '_' alike). Prints one reason line per test and each changed file "
             "with no paired test. With --select/--exclude only tests matching both run. "
             "Without git or BASE nothing runs (exit 64); with no test to run it says so "
             "and exits 0",
    )
    p.add_argument(
        "--jobs", type=int, default=DEFAULT_JOBS,
        help="parallel suite count (full repository runs are capped at 4; on a server whose load is "
             "above its core count a run goes on one suite at a time)",
    )
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    p.add_argument(
        "--deadline", type=int, default=None,
        help="whole-run wall-clock seconds; past it running suites stop as timeouts "
             "and unstarted suites are reported without running (default: none)",
    )
    p.add_argument(
        "--retries", type=int, default=0,
        help="extra attempts for flaky-timing baseline suites; full repository runs require at least 1",
    )
    p.add_argument(
        "--retry-budget", type=int, default=None,
        help="total seconds the serial retry pass may spend (default: --timeout)",
    )
    p.add_argument(
        "--isolation",
        choices=ISOLATION_PROFILES,
        default="isolated",
        help="Explicit single-profile override (used by Phase 5 narrow_verify commands). "
        "Without this flag the per-suite profile is decided by tools/test-isolation.tsv. "
        "ci-like is diagnostic-only, requires --select or --changed, and is not a local pre-CI gate.",
    )
    p.add_argument("--report-only", action="store_true")
    p.add_argument(
        "--xpass-nonfatal", action="store_true",
        help="report XPASS (baseline known-fail that passed) without failing the run; "
             "for environments that did not seed the baseline (MA-W1-011)",
    )
    p.add_argument("--report", type=Path, default=None)
    p.add_argument(
        "--diagnostics-dir",
        type=Path,
        default=None,
        help="write stdout/stderr for every attempt of each failing suite",
    )
    p.add_argument("--root", type=Path, default=ROOT)
    p.add_argument("--baseline", type=Path, default=ROOT / "tools" / "test-baseline.tsv")
    p.add_argument("--isolation-tsv", type=Path, default=ROOT / "tools" / "test-isolation.tsv")
    p.add_argument("--no-leak-sweep", action="store_true", help="diagnostic only; never used in CI")
    p.add_argument(
        "--strict-leak-sweep", action="store_true",
        help="single-tenant mode (CI): a new live-state path this run could not "
             "attribute to any observed PGID (LIVE-STATE-UNATTRIBUTED) fails the "
             "run. Without it such a path is reported as an advisory and only a "
             "positively own-attributed write (LIVE-STATE-LEAK) is fatal, so a "
             "concurrent session's fast write cannot fail a local run.",
    )
    p.add_argument("--compare-baseline", action="store_true")
    p.add_argument(
        "--shard", action="append", default=[], metavar="I/N",
        help="run only shard I of N (1-based) of the selected suites, split by the "
             "committed duration table; works with every --isolation profile and "
             "keeps the full-run policy for a whole-repository run",
    )
    p.add_argument(
        "--suite-list", type=Path, default=None,
        help="write the selected suite manifest (before running) for --verify-shards",
    )
    p.add_argument(
        "--verify-shards", type=Path, default=None, metavar="DIR",
        help="select each shard's latest numeric attempt under DIR (legacy ranks as zero), "
             "then check its manifest/report against census-suite-list.tsv with no missing "
             "or duplicate suite and exit",
    )
    p.add_argument("--durations", type=Path, default=ROOT / "tools" / "test-durations.tsv",
                   help="suite duration table used to balance --shard")
    p.add_argument("--fingerprint", action="store_true",
                   help="print the current environment fingerprint and exit")
    p.add_argument("--fingerprint-explain", action="store_true",
                   help="print the fingerprint inputs as JSON and exit")
    p.add_argument("--seed-baseline", type=Path, default=None,
                   help="write a proposed baseline TSV stamped with the current "
                        "fingerprint; never rewrites the repository baseline")
    p.add_argument("--base-report", type=Path)
    p.add_argument("--head-report", type=Path)
    return p


def execution_policy_errors(args: argparse.Namespace, root: Path) -> list[str]:
    """Reject expensive runner shapes that invalidate the measured policy.

    Fixture repositories used by this module's own tests are intentionally not
    treated as the Hearting full corpus.  The full-run requirements apply only
    when the canonical repository root is selected without a narrowing glob.
    """
    if args.census:
        return []
    errors = []
    if args.jobs < 1:
        errors.append("--jobs must be positive")
    if args.retries < 0:
        errors.append("--retries must be non-negative")
    narrowed = bool(args.select) or args.changed is not None
    if args.isolation == "ci-like" and not narrowed:
        errors.append(
            "--isolation=ci-like is diagnostic-only and requires --select or --changed; "
            "it is not a supported local pre-CI gate"
        )
    full_repository_run = root == ROOT.resolve() and not narrowed
    if full_repository_run:
        if args.retries < 1:
            errors.append("full repository runs require --retries 1 or greater")
        if args.jobs > DEFAULT_JOBS:
            errors.append(
                f"full repository runs require --jobs <= {DEFAULT_JOBS}; "
                "parallel owners share runner capacity"
            )
    return errors


def cmd_census(suites: list[Path], root: Path) -> int:
    py = sum(1 for s in suites if s.name.endswith(".py"))
    sh = sum(1 for s in suites if s.name.endswith(".sh"))
    print(f"collected={len(suites)} py={py} sh={sh}")
    return 0


def server_busy() -> bool:
    """More work waits on this shared server than it has cores: a run then starts its next suite only
    when its earlier ones have ended. A CI runner belongs to one run and keeps every slot."""
    return not os.environ.get("CI") and os.getloadavg()[0] > (os.cpu_count() or 1)


def run_profile(
    suites: list[Path],
    root: Path,
    profile: str,
    jobs: int,
    timeout: int,
    install_prefix: Path | None,
    durations: dict[str, float] | None = None,
) -> list[SuiteResult]:
    """Run one profile's suites. With ``durations`` the parallel batch starts
    longest-first, so a long suite cannot begin last and set the wall time;
    the returned order is always the input order."""
    results_by_index: dict[int, SuiteResult] = {}
    tmp_by_index: dict[int, Path] = {}
    tmp_identity_by_index: dict[int, tuple[int, int, int] | None] = {}
    finalized_indices: set[int] = set()

    def make_env(idx: int) -> dict[str, str]:
        tmp = Path(tempfile.mkdtemp(prefix=f"w1-{profile}-{idx}-", dir=str(choose_suite_temp_parent())))
        tmp_by_index[idx] = tmp
        tmp_identity_by_index[idx] = register_fixture_root(tmp)
        if profile == "isolated":
            return build_isolated_env(tmp, root)
        if profile == "installed-layout":
            assert install_prefix is not None
            return build_installed_layout_env(tmp, install_prefix)
        if profile == "live-registry":
            env = build_isolated_env(tmp, root)
            env["HOME"] = os.environ.get("HOME", env["HOME"])
            return env
        if profile == "ci-like":
            return build_ci_like_env(tmp, root)
        raise ValueError(profile)

    def run_reaped(idx: int, suite: Path, env: dict[str, str]) -> SuiteResult:
        # A suite's detached fixtures end with that suite, not with the whole
        # profile. Outputs are drained after owned helpers settle and before
        # the exact attempt root is removed.
        try:
            return run_suite_with_scratch(
                suite, root, env, profile, timeout,
                tmp_by_index[idx], tmp_identity_by_index[idx],
            )
        finally:
            finalized_indices.add(idx)

    def prepare_env(idx: int, suite: Path) -> dict[str, str]:
        relpath = suite_relpath(root, suite)
        started = time.monotonic()
        _suite_progress("suite_prepare_start", relpath, profile)
        try:
            env = make_env(idx)
        except BaseException as exc:
            if idx in tmp_by_index:
                try:
                    cleanup_suite_tmp_root(
                        tmp_by_index[idx], expected_identity=tmp_identity_by_index[idx]
                    )
                finally:
                    finalized_indices.add(idx)
            _suite_progress(
                "suite_prepare_end", relpath, profile,
                result="error", error_type=type(exc).__name__,
                duration_s=round(time.monotonic() - started, 3),
            )
            raise
        _suite_progress(
            "suite_prepare_end", relpath, profile,
            result="ready", duration_s=round(time.monotonic() - started, 3),
        )
        return env

    try:
        indexed = list(enumerate(suites))
        parallel = [
            (idx, suite)
            for idx, suite in indexed
            if suite_relpath(root, suite) not in SERIAL_SUITES
        ]
        if durations is not None:
            weights = shard_weights([suite_relpath(root, suite) for _, suite in parallel], durations)
            parallel.sort(key=lambda item: (-weights[suite_relpath(root, item[1])], item[0]))
        serial = [
            (idx, suite)
            for idx, suite in indexed
            if suite_relpath(root, suite) in SERIAL_SUITES
        ]
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            pending = {}
            remaining_suites = iter(parallel)

            def submit_next() -> bool:
                try:
                    idx, suite = next(remaining_suites)
                except StopIteration:
                    return False
                env = prepare_env(idx, suite)
                pending[pool.submit(run_reaped, idx, suite, env)] = idx
                return True

            def fill() -> None:
                while len(pending) < max(1, jobs) and not (pending and server_busy()):
                    if not submit_next():
                        break

            fill()
            while pending:
                # A run that holds back looks again while its own suites still go on.
                completed, _ = wait(pending, timeout=15, return_when=FIRST_COMPLETED)
                for fut in completed:
                    idx = pending.pop(fut)
                    results_by_index[idx] = fut.result()
                fill()

        # The pool context has joined every parallel suite before an exclusive
        # suite starts. Preserve the original corpus order in the returned
        # report even though execution order is deliberately different.
        for idx, suite in serial:
            env = prepare_env(idx, suite)
            results_by_index[idx] = run_reaped(idx, suite, env)
    finally:
        for idx, tmp in tmp_by_index.items():
            if idx not in finalized_indices:
                cleanup_suite_tmp_root(
                    tmp, expected_identity=tmp_identity_by_index[idx],
                )
    return [results_by_index[idx] for idx in range(len(suites))]


def _run_main(argv: list[str]) -> int:
    args = build_arg_parser().parse_args(argv)
    global _RUN_DEADLINE
    if args.deadline is not None and args.deadline <= 0:
        print("--deadline must be a positive number of seconds", file=sys.stderr)
        return 64
    _RUN_DEADLINE = None if args.deadline is None else time.monotonic() + args.deadline
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _stop_on_signal)
    import artifact_context
    context = artifact_context.resolve_context(environ=os.environ)
    mode_flags = {"--census", "--report-only", "--fingerprint", "--fingerprint-explain",
                  "--compare-baseline", "--verify-shards"}
    route_test = (context.route and context.node
                  and context.route.get("capability") == "autopilot-code"
                  and (context.node_id in {"test", "verification"}
                       or context.node.get("completion_gate") == "code-test"))
    if route_test:
        # Explicit routed paths remain subject to the same declared node scope.
        for role, value in (("test-report", args.report), ("test-diagnostics", args.diagnostics_dir)):
            if value is not None:
                context.resolve_output(role, explicit=value)
        if not mode_flags.intersection(argv):
            if "--root" not in argv and not any(value.startswith("--root=") for value in argv):
                if context.source_worktree:
                    args.root = context.source_worktree
            if args.report is None:
                binding = context.resolve_output("test-report")
                if binding and binding.path:
                    args.report = binding.path
            if args.diagnostics_dir is None:
                binding = context.resolve_output("test-diagnostics")
                if binding and binding.path:
                    args.diagnostics_dir = binding.path

    if args.compare_baseline:
        if not args.base_report or not args.head_report:
            print("--compare-baseline requires --base-report and --head-report", file=sys.stderr)
            return 64
        return compare_baseline(args.base_report, args.head_report)

    if args.verify_shards:
        return verify_shards(args.verify_shards)

    # The fingerprint describes the environment suites will actually run in, so
    # it is computed from a representative profile env rather than the caller's.
    with tempfile.TemporaryDirectory(prefix="fingerprint-") as fp_tmp:
        fp_root = Path(fp_tmp)
        if args.isolation == "ci-like":
            fp_env = build_ci_like_env(fp_root, args.root.resolve())
        else:
            fp_env = build_isolated_env(fp_root, args.root.resolve())
        run_fingerprint = environment_fingerprint(fp_env, args.isolation)
        fp_inputs = fingerprint_inputs(fp_env, args.isolation)

    if args.fingerprint_explain:
        print(json.dumps({"fingerprint": run_fingerprint, "inputs": fp_inputs},
                         sort_keys=True, indent=2))
        return 0
    if args.fingerprint:
        print(run_fingerprint)
        return 0

    root = args.root.resolve()
    policy_errors = shard_usage_errors(args) + execution_policy_errors(args, root)
    if policy_errors:
        for error in policy_errors:
            print(error, file=sys.stderr)
        return 64
    if args.isolation == "ci-like":
        print(
            "NOTICE: --isolation=ci-like is a selected-suite diagnostic profile, "
            "not a supported local pre-CI gate.",
            file=sys.stderr,
        )
    # --changed pairs names against the whole corpus, so it always walks.
    suites = suites_named_by(root, args.select) if args.changed is None else None
    if suites is None:
        suites = collect_suites(root)

    relpaths = [suite_relpath(root, s) for s in suites]
    selected = suites
    if args.select:
        selected = [s for s, r in zip(suites, relpaths) if any(glob_match(r, g) for g in args.select)]
    if args.exclude:
        rel_selected = [suite_relpath(root, s) for s in selected]
        selected = [s for s, r in zip(selected, rel_selected) if not any(glob_match(r, g) for g in args.exclude)]
    changed_scope: set[str] | None = None
    if args.changed is not None:
        try:
            merge_base, changed = changed_files(root, args.changed)
        except ChangedFilesError as exc:
            print(f"run-tests: --changed: {exc}; no test was run", file=sys.stderr)
            return 64
        print(f"changed: base {args.changed}, merge-base {merge_base[:9]}, changed files {len(changed)}")
        picked, reasons = select_changed_suites(root, changed, relpaths)
        for line in reasons:
            print(line)
        sys.stdout.flush()
        changed_scope = set(picked)
        selected = [s for s in selected if suite_relpath(root, s) in changed_scope]
        if len(selected) < len(picked):
            print(f"changed: --select/--exclude leave {len(selected)} of {len(picked)} tests")
        if not selected:
            print("changed: no test to run")
            if args.report:
                write_report(args.report, [])
            return 0

    # Sharding splits what --select/--exclude/--changed left. STALE below is still judged
    # against the whole corpus, so it needs the pre-split view.
    shard_index = shard_count = 0
    durations: dict[str, float] | None = None
    if args.shard:
        shard_index, shard_count = parse_shard(args.shard[0])
        try:
            durations = load_durations(args.durations)
        except BaselineError as exc:
            print(f"duration table error: {exc}", file=sys.stderr)
            return 65
        selected_rel = [suite_relpath(root, s) for s in selected]
        mine = set(partition_shards(selected_rel, durations, shard_count, args.jobs)[shard_index - 1])
        selected = [s for s, r in zip(selected, selected_rel) if r in mine]

    if args.suite_list:
        label = f"{shard_index}/{shard_count}" if args.shard else "all"
        write_suite_list(args.suite_list, label, [suite_relpath(root, s) for s in selected])

    if args.census:
        return cmd_census(selected, root)

    try:
        baseline = load_baseline(args.baseline, run_fingerprint)
        isolation_tsv = load_isolation_tsv(args.isolation_tsv)
    except BaselineError as exc:
        print(f"baseline parse error: {exc}", file=sys.stderr)
        return 65

    today = datetime.date.today().isoformat()

    # A shard starts from a fresh checkout; a hand-picked run leaves the user's index alone.
    if args.shard:
        store_checkout_file_times(root)

    before_leak = set() if args.no_leak_sweep else live_state_snapshot()
    global_fd_stop_event = threading.Event()
    global_fd_observations: dict[str, set[int]] = {}
    global_fd_lock = threading.Lock()
    global_fd_thread: threading.Thread | None = None
    if not args.no_leak_sweep and os.path.isdir("/proc"):
        global_fd_thread = threading.Thread(
            target=_sample_all_live_state_fd_holders,
            args=(global_fd_stop_event, global_fd_observations, global_fd_lock),
            daemon=True,
        )
        global_fd_thread.start()

    # STALE must be judged against the full repo corpus (a suite file that no
    # longer exists), not the --exclude-narrowed run set — excluding one known
    # suite from an otherwise-full run does not make other baseline rows
    # stale. --select is different: it expresses "only look at this narrow
    # subset", so a baseline row outside every --select glob is simply out of
    # scope for this invocation, not evidence of staleness. (When --select named
    # existing files, `suites` holds just those, and no other row is in scope.)
    full_corpus_relpaths = {suite_relpath(root, s) for s in suites}
    stale_rows: list[dict[str, str]] = []
    for (suite_path, test_id) in baseline:
        if args.select and not any(glob_match(suite_path, g) for g in args.select):
            continue
        if changed_scope is not None and suite_path not in changed_scope:
            continue  # --changed narrows like --select
        if args.shard and shard_index != 1:
            continue  # shard 1 alone reports a stale row, so the merged report has it once
        if suite_path not in full_corpus_relpaths:
            stale_rows.append(
                {
                    "suite_path": suite_path,
                    "test_id": test_id,
                    "verdict": "STALE",
                    "kind": "",
                    "isolation_profile": "",
                    "duration_s": "",
                    "detail": "baseline suite file not collected (missing or renamed)",
                }
            )

    # Decide per-suite profile.
    explicit_profile = args.isolation
    isolation_flag_given = any(a == "--isolation" or a.startswith("--isolation=") for a in argv)
    profile_of: dict[str, str] = {}
    for r in (suite_relpath(root, s) for s in selected):
        needs_row = isolation_tsv.get(r)
        if needs_row is not None and not isolation_flag_given:
            profile_of[r] = needs_row["needs"]
        else:
            profile_of[r] = explicit_profile

    suites_by_profile: dict[str, list[Path]] = {p: [] for p in ISOLATION_PROFILES}
    for suite, r in zip(selected, (suite_relpath(root, s) for s in selected)):
        suites_by_profile[profile_of[r]].append(suite)

    install_prefix = None
    if suites_by_profile["installed-layout"]:
        install_prefix = get_installed_layout_prefix()
        if install_prefix is None:
            print("FATAL: installed-layout fixture construction failed", file=sys.stderr)
            if not args.report_only:
                return 70

    all_results: list[SuiteResult] = []
    results_by_suite: dict[str, list[SuiteResult]] = {}
    for profile in ISOLATION_PROFILES:
        batch = suites_by_profile[profile]
        if not batch:
            continue
        batch_results = run_profile(batch, root, profile, args.jobs, args.timeout, install_prefix,
                                    durations)
        all_results.extend(batch_results)
        for result in batch_results:
            results_by_suite.setdefault(result.relpath, []).append(result)

    # Retries are deliberately limited to baseline rows explicitly marked as
    # flaky-timing. Every attempt receives a fresh isolated environment.
    retry_budget_exhausted: set[str] = set()
    unlisted_retried: set[str] = set()
    if args.retries:
        # The retry pass re-runs flaky suites serially after the main run, and
        # nothing bounded its total cost: N flaky suites could each consume the
        # full per-suite timeout. The per-suite timeout still applies to every
        # attempt; --retry-budget bounds the sum (P3).
        retry_budget = args.retry_budget if args.retry_budget is not None else args.timeout
        retry_spent = 0.0
        retry_order = sorted(
            selected,
            key=lambda suite: (
                min((row.duration_s for row in results_by_suite.get(
                    suite_relpath(root, suite), [])), default=float("inf")),
                selected.index(suite),
            ),
        )
        for suite in retry_order:
            rel = suite_relpath(root, suite)
            rows = [row for (sp, _), row in baseline.items() if sp == rel]
            # A foreign row cannot select a suite for retry aggregation either.
            # The aggregate branch below computes its verdict directly instead
            # of going through classify_result(), so without this filter it
            # would be a side entrance around the P8 contract: a failing suite
            # whose only row is foreign could come out KNOWN-FAIL.
            flaky_declared = any(
                row["reason"].startswith("flaky-timing:")
                and baseline_row_applicable(row, run_fingerprint)
                for row in rows
            )
            # An unlisted suite that failed under the parallel main run also gets
            # one serial retry: a load- or timing-sensitive test that passes alone
            # is reported as FLAKY-PASS instead of failing the whole run, while a
            # suite that fails again still fails. Suites with any baseline row keep
            # the baseline contract (no side entrance around a declared failure).
            failed_unlisted = (not rows) and any(
                not r.passed for r in results_by_suite.get(rel, [])
            )
            if not (flaky_declared or failed_unlisted):
                continue
            if failed_unlisted:
                unlisted_retried.add(rel)
            profile = profile_of[rel]
            extra: list[SuiteResult] = []
            for _ in range(args.retries):
                remaining = retry_budget - retry_spent
                if remaining <= 0:
                    retry_budget_exhausted.add(rel)
                    break
                # Past the run deadline the retry is recorded as not started
                # instead of run: a flaky suite's unfinished retry must not
                # leave a passing or known-fail aggregate behind.
                run_left = _deadline_remaining()
                if run_left is not None:
                    if run_left <= 0:
                        if flaky_declared:
                            _suite_progress("suite_not_started", rel, profile,
                                            result=RUN_DEADLINE_KIND, duration_s=0.0)
                            extra.append(deadline_not_started_result(rel, profile))
                        break
                    remaining = min(remaining, run_left)
                # Checking the budget only *before* an attempt does not bound
                # it: with 1s left and --timeout 600 the attempt could still
                # run 600s. Clamp this attempt's timeout to what is left,
                # preserving the float remainder -- truncating a sub-second
                # remainder to int(0) and then flooring it back up to a
                # 1-second minimum would silently hand out more budget than
                # was left. A positive clamp (remaining < args.timeout but
                # still > 0) ran to completion within its budget and is not
                # exhausted; only remaining <= 0 is.
                attempt_timeout = min(float(args.timeout), remaining)
                attempt_results = run_profile(
                    [suite], root, profile, 1, attempt_timeout, install_prefix
                )
                extra.extend(attempt_results)
                retry_spent += sum(r.duration_s for r in attempt_results)
            results_by_suite[rel].extend(extra)

    # Undeclared/unneeded isolation opt-out detection: only for suites that
    # actually failed under `isolated` and have no declared opt-out anywhere.
    # Each hard-fail record is (key, verdict, kind, signature) so the summary
    # line can name what happened, not just which suite::test failed.
    hard_failures: list[tuple[str, str, str, str]] = []
    xpass_nonfatal: list[str] = []
    report_rows: list[dict[str, str]] = []
    verdict_counts: dict[str, int] = {}
    skip_events = 0  # skip events of each passing first attempt (see extract_unittest_counts), not tests
    # One summary line per test name that failed and then passed, so a log grep
    # across CI runs counts how often each test flakes (a suite row keeps only
    # the names, folded into one detail field).
    flaky_names: list[str] = []

    isolation_sensitive: dict[str, bool] = {}
    for result in all_results:
        if result.profile != "isolated" or result.passed:
            continue
        r = result.relpath
        if r in isolation_tsv:
            continue  # declared; handled by ISOLATION-OPTOUT-UNNEEDED below via its own profile run.
        if (r, "-") in baseline or any(sp == r for (sp, _tid) in baseline):
            continue  # covered by baseline known-failure contract instead.
        if install_prefix is None:
            continue
        env_tmp = Path(tempfile.mkdtemp(prefix="w1-isosense-", dir=str(choose_suite_temp_parent())))
        env_identity = register_fixture_root(env_tmp)
        try:
            probe_env = build_installed_layout_env(env_tmp, install_prefix)
            probe = run_suite_with_scratch(
                root / r, root, probe_env, "installed-layout", args.timeout,
                env_tmp, env_identity,
            )
        finally:
            cleanup_suite_tmp_root(env_tmp, expected_identity=env_identity)
        if probe.passed:
            isolation_sensitive[r] = True

    for suite_path in isolation_sensitive:
        report_rows.append(
            {
                "suite_path": suite_path,
                "test_id": "-",
                "verdict": "UNDECLARED-ISOLATION-OPTOUT",
                "kind": "",
                "isolation_profile": "isolated",
                "duration_s": "",
                "detail": "isolated FAIL + installed-layout PASS, not declared in test-isolation.tsv or test-baseline.tsv",
            }
        )
        verdict_counts["UNDECLARED-ISOLATION-OPTOUT"] = verdict_counts.get("UNDECLARED-ISOLATION-OPTOUT", 0) + 1
        hard_failures.append((
            f"{suite_path}::-", "UNDECLARED-ISOLATION-OPTOUT", "",
            "isolated FAIL + installed-layout PASS, not declared",
        ))

    for suite_path, row in isolation_tsv.items():
        matching = [r for r in all_results if r.relpath == suite_path and r.profile == "isolated"]
        if matching and matching[0].passed:
            report_rows.append(
                {
                    "suite_path": suite_path,
                    "test_id": "-",
                    "verdict": "ISOLATION-OPTOUT-UNNEEDED",
                    "kind": "",
                    "isolation_profile": "isolated",
                    "duration_s": "",
                    "detail": "declared opt-out but passes under isolated",
                }
            )
            verdict_counts["ISOLATION-OPTOUT-UNNEEDED"] = verdict_counts.get("ISOLATION-OPTOUT-UNNEEDED", 0) + 1
            hard_failures.append((
                f"{suite_path}::-", "ISOLATION-OPTOUT-UNNEEDED", "",
                "declared opt-out but passes under isolated",
            ))

    processed_flaky: set[str] = set()
    for result in all_results:
        needs_row = isolation_tsv.get(result.relpath)
        skip_leak = needs_row is not None and needs_row.get("needs") == "live-registry"
        attempt_results = results_by_suite.get(result.relpath, [result])
        flaky_rows = [
            row for (sp, _), row in baseline.items()
            if sp == result.relpath
            and row["reason"].startswith("flaky-timing:")
            and baseline_row_applicable(row, run_fingerprint)
        ]
        if args.retries and flaky_rows:
            # all_results contains the first attempt for each suite; the
            # retry attempts are retained in results_by_suite. Emit one
            # aggregate row per flaky suite, not one row per attempt.
            if result.relpath in processed_flaky:
                continue
            processed_flaky.add(result.relpath)
            expected = {row["expected_failure_kind"] for row in flaky_rows}
            outcomes = []
            mismatch = False
            for attempt in attempt_results:
                if attempt.run_deadline:
                    outcomes.append(RUN_DEADLINE_KIND)
                elif attempt.passed:
                    outcomes.append("pass")
                else:
                    actual = classify_kind(attempt)
                    if actual not in expected:
                        mismatch = True
                        outcomes.append("kind-mismatch")
                    else:
                        outcomes.append("known-fail")
            # Aggregating per-attempt rows into one whole-file row loses which
            # test failed; keep the failing ids so a different failure inside a
            # flaky suite cannot hide behind the aggregate (P3).
            failing_ids = sorted({
                test_id
                for attempt in attempt_results
                if not attempt.passed
                for test_id in attempt.failing_test_ids
            })
            detail = f"attempts={len(outcomes)}; outcomes={','.join(outcomes)}; policy=flaky-timing"
            if failing_ids:
                detail += f"; failing={','.join(failing_ids)}"
            if result.relpath in retry_budget_exhausted:
                detail += "; retry-budget-exhausted"
            deadline_verdict = retry_aggregate_deadline(result.relpath, attempt_results, detail)
            if deadline_verdict is not None:
                verdicts = [deadline_verdict]
            else:
                # A flaky-timing suite's all-pass aggregate is not a genuine
                # unexpected pass: one run (or one budget-limited run) proves
                # nothing about a suite explicitly declared flaky, so it gets its
                # own non-fatal verdict distinct from a non-flaky suite's XPASS.
                verdict = (
                    "KIND-MISMATCH" if mismatch
                    else "FLAKY-PASS" if all(x == "pass" for x in outcomes)
                    else "KNOWN-FAIL" if all(x == "known-fail" for x in outcomes)
                    else "FLAKY-KNOWN-FAIL"
                )
                verdicts = [Verdict(result.relpath, "-", verdict, detail=detail)]
                if verdict == "FLAKY-PASS":
                    flaky_names.extend(_flaky_name_lines(result.relpath, attempt_results))
        elif result.relpath in unlisted_retried and len(attempt_results) > 1:
            retries = attempt_results[1:]
            failing_ids = sorted({
                test_id for attempt in attempt_results
                if not attempt.passed for test_id in attempt.failing_test_ids
            })
            outcomes = ",".join(
                RUN_DEADLINE_KIND if a.run_deadline else "pass" if a.passed else "fail"
                for a in attempt_results
            )
            detail = f"attempts={len(attempt_results)}; outcomes={outcomes}; policy=unlisted-serial-retry"
            if failing_ids:
                detail += f"; failing={','.join(failing_ids)}"
            deadline_verdict = retry_aggregate_deadline(result.relpath, attempt_results, detail)
            if deadline_verdict is not None:
                verdicts = [deadline_verdict]
            elif any(attempt.passed for attempt in retries):
                verdicts = [Verdict(result.relpath, "-", "FLAKY-PASS", detail=detail)]
                flaky_names.extend(_flaky_name_lines(result.relpath, attempt_results))
            else:
                verdicts = classify_result(retries[-1], baseline, today, run_fingerprint)
        else:
            verdicts = classify_result(result, baseline, today, run_fingerprint)
        skip_events += result.tests_skipped
        for v in verdicts:
            verdict_counts[v.verdict] = verdict_counts.get(v.verdict, 0) + 1
            result_kind = v.kind if v.kind is not None else (
                test_failure_kind(result, v.test_id) if not result.passed else "")
            signature = failure_signature(result) if not result.passed else ""
            report_rows.append(
                {
                    "suite_path": v.suite_path,
                    "test_id": v.test_id,
                    "verdict": v.verdict,
                    "kind": result_kind,
                    "isolation_profile": result.profile,
                    "duration_s": f"{result.duration_s:.2f}",
                    "detail": v.detail or (f"signature={signature}" if not result.passed else ""),
                }
            )
            if v.verdict in HARD_FAIL_VERDICTS:
                if v.verdict == "XPASS" and args.xpass_nonfatal:
                    # MA-W1-007/MA-W1-011: the known-failure baseline was seeded
                    # in one environment; a suite that passes elsewhere is an
                    # unexpected pass to review, not a regression. CI opts in
                    # until the baseline carries an environment fingerprint.
                    xpass_nonfatal.append(f"{v.suite_path}::{v.test_id}")
                else:
                    hard_failures.append((f"{v.suite_path}::{v.test_id}", v.verdict, result_kind, v.detail or signature))
        _ = skip_leak  # per-suite leak exemption is enforced globally below

    for row in stale_rows:
        verdict_counts[row["verdict"]] = verdict_counts.get(row["verdict"], 0) + 1
        report_rows.append(row)
        hard_failures.append((f"{row['suite_path']}::{row['test_id']}", row["verdict"], "", row["detail"]))

    collected_total = len(selected)
    profile_subtotal = sum(len(v) for v in suites_by_profile.values())
    if profile_subtotal != collected_total:
        print(
            f"FATAL: profile subtotal ({profile_subtotal}) != collected ({collected_total})",
            file=sys.stderr,
        )
        hard_failures.append((
            "__profile_subtotal_mismatch__::-", "ERROR", "internal",
            f"profile subtotal ({profile_subtotal}) != collected ({collected_total})",
        ))

    leak_new: set[str] = set()
    if global_fd_thread is not None:
        global_fd_stop_event.set()
        global_fd_thread.join(timeout=2.0)
    if not args.no_leak_sweep:
        after_leak = live_state_snapshot()
        live_registry_suites = {sp for sp, row in isolation_tsv.items() if row["needs"] == "live-registry"}
        new_entries = after_leak - before_leak
        with _OWNED_LIVE_PATHS_LOCK:
            owned_by_suite_snapshot = {k: set(v) for k, v in _OWNED_LIVE_PATHS_BY_SUITE.items()}
        with _FIXTURE_ROOTS_LOCK:
            fixture_roots_snapshot = list(_FIXTURE_ROOTS)
        with _ALL_RUN_PGIDS_LOCK:
            all_run_pgids_snapshot = set(_ALL_RUN_PGIDS)
            run_pgid_suite_snapshot = dict(_RUN_PGID_SUITE)
        with global_fd_lock:
            global_fd_snapshot = {k: set(v) for k, v in global_fd_observations.items()}

        def _owning_suite(path: str) -> str | None:
            for suite_rel, owned_paths in owned_by_suite_snapshot.items():
                if path in owned_paths:
                    return suite_rel
            return None

        def _under_fixture_root(path: str) -> bool:
            return any(path == fr or path.startswith(fr + os.sep) for fr in fixture_roots_snapshot)

        def _has_positive_foreign_evidence(path: str) -> bool:
            # Positive evidence a PGID this run never spawned held the path
            # open at some point -- the only basis for the non-fatal foreign
            # advisory. A PGID this run *did* spawn (own suite the per-suite
            # sampler simply missed) does not count as foreign evidence.
            return bool(global_fd_snapshot.get(path, set()) - all_run_pgids_snapshot)

        def _own_pgid_evidence(path: str) -> set[int]:
            # Positive evidence one of this run's own suite PGIDs held the
            # path open, seen by the whole-run sampler even when the
            # per-suite sampler missed it.
            return global_fd_snapshot.get(path, set()) & all_run_pgids_snapshot

        owned_new: set[str] = set()
        foreign_new: set[str] = set()
        unattributed_new: set[str] = set()
        for entry in sorted(new_entries):
            owner = _owning_suite(entry)
            if owner is not None:
                if owner in live_registry_suites:
                    # A declared live-registry suite touching the live
                    # registry is deliberate, not a leak to report at all.
                    continue
                owned_new.add(entry)
            elif _under_fixture_root(entry):
                owned_new.add(entry)
            elif _own_pgid_evidence(entry):
                own_pgids = _own_pgid_evidence(entry)
                if all(
                    run_pgid_suite_snapshot.get(pgid) in live_registry_suites
                    for pgid in own_pgids
                ):
                    # Same deliberate case as the per-suite branch above,
                    # reached when only the whole-run sampler saw the fd.
                    continue
                owned_new.add(entry)
            elif _has_positive_foreign_evidence(entry):
                foreign_new.add(entry)
            else:
                # Neither positive own evidence nor positive foreign
                # evidence. Absence is never the basis for a fatal verdict:
                # the samplers poll open fds every 0.2s, so any fast
                # open/write/close -- this run's or a concurrent session's --
                # lands here regardless of who wrote it. Reported loudly as
                # an advisory, fatal only under --strict-leak-sweep, whose
                # single-tenant environment makes "nobody else could have
                # written it" a sound inference.
                unattributed_new.add(entry)

        if foreign_new:
            for entry in sorted(foreign_new):
                print(f"LIVE-STATE-OBSERVED-FOREIGN: {entry}", file=sys.stderr)

        leak_new = owned_new
        if leak_new:
            for entry in sorted(leak_new):
                print(f"LIVE-STATE-LEAK: {entry}", file=sys.stderr)
            hard_failures.append((
                "__live_state_leak__::-", "ERROR", "internal",
                f"{len(leak_new)} new live-state path(s) written during the run",
            ))

        if unattributed_new:
            for entry in sorted(unattributed_new):
                print(f"LIVE-STATE-UNATTRIBUTED: {entry}", file=sys.stderr)
            print(f"live-state-unattributed={len(unattributed_new)}", file=sys.stderr)
            if args.strict_leak_sweep:
                hard_failures.append((
                    "__live_state_unattributed__::-", "ERROR", "internal",
                    f"{len(unattributed_new)} new live-state path(s) with no positive own or foreign evidence",
                ))

    if args.diagnostics_dir:
        try:
            diagnostic_suites, diagnostic_attempts = write_failure_diagnostics(
                args.diagnostics_dir, results_by_suite
            )
            print(
                f"diagnostics={args.diagnostics_dir} "
                f"failing_suites={diagnostic_suites} attempts={diagnostic_attempts}"
            )
        except OSError as exc:
            detail = f"{exc.__class__.__name__}: {exc}"
            print(f"FATAL: diagnostics write failed: {detail}", file=sys.stderr)
            hard_failures.append(
                ("__diagnostics_write__::-", "ERROR", "internal", detail)
            )

    if args.report:
        write_report(args.report, report_rows)
    if args.seed_baseline:
        # The proposal must never become the contract by accident: writing it
        # over the configured baseline would replace the whole row set with the
        # current run's hard failures. Plain resolve() equality misses a
        # differently-named hardlink to the same inode, so prefer samefile()
        # and only fall back to resolve() when one side does not exist yet
        # (samefile() requires both paths to exist).
        if _same_baseline_target(args.seed_baseline, args.baseline):
            print("--seed-baseline must not target the configured --baseline",
                  file=sys.stderr)
            return 64
        seeded = write_seed_baseline(args.seed_baseline, report_rows, run_fingerprint, today)
        print(f"seed-baseline={args.seed_baseline} rows={seeded}")

    total = len(selected)
    print(f"collected={total}")
    print(f"env: jobs={args.jobs} nproc={os.cpu_count()} timeout={args.timeout} profile={explicit_profile}")
    print(f"fingerprint={run_fingerprint}")
    for key in ("PASS", "SKIPPED", "FAIL", "ERROR", "TIMEOUT", "KNOWN-FAIL", "FLAKY-KNOWN-FAIL", "FLAKY-PASS", "XPASS", "STALE", "EXPIRED", "KIND-MISMATCH",
                "BASELINE-FOREIGN",
                "UNDECLARED-ISOLATION-OPTOUT", "ISOLATION-OPTOUT-UNNEEDED"):
        if key in verdict_counts:
            print(f"{key}={verdict_counts[key]}")
    if skip_events:
        print(f"skip-events={skip_events}")
    unclassified = sum(1 for row in report_rows if row["verdict"] == "KNOWN-FAIL")
    for profile in ISOLATION_PROFILES:
        print(f"profile[{profile}]={len(suites_by_profile[profile])}")

    for line in flaky_names:
        print(line)
    with _REAPED_LOCK:
        for line in sorted(_REAPED_SUMMARY):
            print(line)
    if xpass_nonfatal:
        print(f"XPASS-NONFATAL={len(xpass_nonfatal)}")
        for item in xpass_nonfatal:
            print(f"xpass: {item}")
    if hard_failures:
        # Name every hard failure in the summary: a CI log that only carries
        # the counts cannot be diagnosed without the report artifact
        # (2026-08-30, six CI-only failures with no suite names).
        print(f"HARD-FAIL={len(hard_failures)}")
        tailed: set[str] = set()
        for key, verdict, kind, signature in hard_failures[:100]:
            print(f"hard-fail: {key} verdict={verdict} kind={kind} signature={signature}")
            suite_path = key.split("::", 1)[0]
            if suite_path not in tailed:  # one tail per suite: its report is the same for each test in it
                tailed.add(suite_path)
                for line in _failure_tail(results_by_suite.get(suite_path, [])):
                    print(f"  | {line}")
    if args.report_only:
        return 0
    return 1 if hard_failures else 0


_FAILURE_TAIL_LINES = 12
_FAILURE_TAIL_WIDTH = 300


def _failure_tail(attempts) -> list[str]:
    """The last lines of the last failed attempt's stderr (a unittest report ends with the
    traceback and the assertion's own text), each cut to a readable width, so a hard-fail in
    a CI log names what failed without the report artifact."""
    for attempt in reversed(list(attempts)):
        if attempt.passed:
            continue
        lines = [line.rstrip() for line in (attempt.stderr or "").splitlines() if line.strip()]
        return [line[:_FAILURE_TAIL_WIDTH] for line in lines[-_FAILURE_TAIL_LINES:]]
    return []


def _flaky_name_lines(relpath: str, attempts) -> list[str]:
    """`flaky-pass: <suite>::<test> failed=<n>/<attempts>`, one per failing test name.

    A suite whose failing attempts named no test gets one `<suite>::-` line.
    """
    counts: dict[str, int] = {}
    for attempt in attempts:
        if attempt.passed:
            continue
        for test_id in (attempt.failing_test_ids or ["-"]):
            counts[test_id] = counts.get(test_id, 0) + 1
    return [f"flaky-pass: {relpath}::{test_id} failed={count}/{len(attempts)}"
            for test_id, count in sorted(counts.items())]


def main(argv: list[str]) -> int:
    """Run one invocation and retire its shared layout on every exit path."""
    if argv[:1] == ["--direct-run"]:
        return direct_run(argv[1:])
    try:
        return _run_main(argv)
    finally:
        cleanup_installed_layout()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
