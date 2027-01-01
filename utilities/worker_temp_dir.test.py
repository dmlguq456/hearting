#!/usr/bin/env python3
"""Every worker has one writable temp folder of its own, whatever its harness or repository.

Regression (2026-11-27): in a folder that is not a Git repository every staged
worker failed with EROFS. The non-Git Codex profile is read-only with exact
write roots and had no temp folder, so `/tmp` was read-only for the Codex
worker and for every child it started: a child Codex wrapper's `mktemp`
(reported as `invalid-dispatch-capability`), a Claude child's
`/tmp/claude-<uid>`, an OpenCode child's temp files. A Git worker wrote into the
shared `/tmp` and left its files there for good (2026-12-31).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools"))
import codex_permission_profile as profiles  # noqa: E402
import dispatch_contract  # noqa: E402
import dispatch_headless_main as DISPATCH_MAIN  # noqa: E402
import dispatch_replacement  # noqa: E402
import dispatch_wrapper_common as WRAPPER_COMMON  # noqa: E402
import opencode_runtime  # noqa: E402
import route_authority  # noqa: E402
from execution_access import adapter_default_roots  # noqa: E402
import fixture_processes  # noqa: E402

HARNESSES = ("claude", "codex", "opencode")
ROOT_NAME = f"h{os.getuid()}"
ATTEMPT = "att-ab12cd34" + "0" * 24
CHILD = "att-cd34ab12" + "0" * 24
NAME = f"{ROOT_NAME}/ab12cd34"
CHILD_NAME = f"{ROOT_NAME}/cd34ab12"
TEMP_KEYS = ("TMPDIR", "TMP", "TEMP", "CLAUDE_CODE_TMPDIR")


def load_wrapper(harness):
    spec = importlib.util.spec_from_file_location(
        f"{harness}_worker_temp_fixture", ROOT / f"adapters/{harness}/bin/dispatch-headless.py")
    wrapper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wrapper)
    return wrapper


def write_route(path, source, artifact, source_commit="unversioned"):
    """The route fields the acceptance rule reads (a sealed route carries them too)."""
    path.write_text(json.dumps({"cwd": str(source), "source_commit": source_commit,
                                "artifact_root": str(artifact)}), encoding="utf-8")
    return path


class _Boundary:
    """A real non-Git source folder, its artifact root, its route and a fallback base.

    The fallback base stands in for `/tmp`, so no test makes the real
    `/tmp/h<uid>`.
    """

    def make_boundary(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.base / "docs"
        self.artifact = self.source / ".agent_reports"
        self.artifact.mkdir(parents=True)
        self.route = write_route(self.base / "route.json", self.source, self.artifact)
        self.fallback = self.base / "fallback"
        self.fallback.mkdir()
        self.enterContext(mock.patch.object(WRAPPER_COMMON, "WORKER_TEMP_FALLBACK_BASE", self.fallback))

    def prepare(self, tmpdir, attempt=ATTEMPT):
        return WRAPPER_COMMON.prepare_worker_temp_dir(
            attempt, {"TMPDIR": str(tmpdir)}, source_root=str(self.source), artifact_root=str(self.artifact))


def private(path):
    """A 0700 worker folder below its 0700 root, as an earlier launch left it."""
    for folder in (path.parent, path):
        folder.mkdir(mode=0o700, exist_ok=True)
    return path


class PrepareWorkerTempDirTest(_Boundary, unittest.TestCase):
    def setUp(self):
        self.make_boundary()

    def test_creates_one_private_folder_under_the_inherited_temp(self):
        path = self.prepare(self.base)
        self.assertEqual(path, str(self.base / NAME))
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o700)

    def test_a_workers_worker_gets_its_own_folder_at_the_same_depth(self):
        outer = self.prepare(self.base)
        (Path(outer) / "deeper").mkdir()
        for inherited in (outer, Path(outer) / "deeper"):
            self.assertEqual(self.prepare(inherited, CHILD), str(self.base / CHILD_NAME))
        self.assertEqual(os.listdir(outer), ["deeper"])

    def test_a_sandbox_that_writes_only_its_own_folder_shares_it(self):
        outer = self.prepare(self.base)
        os.chmod(outer, 0o700)
        real_mkdir = os.mkdir

        def read_only_root(path, *args, **kwargs):
            if os.path.lexists(path):
                raise FileExistsError(path)
            if os.path.dirname(path) == str(self.base / ROOT_NAME):
                raise OSError(30, "Read-only file system", path)
            return real_mkdir(path, *args, **kwargs)

        with mock.patch.object(WRAPPER_COMMON.os, "mkdir", side_effect=read_only_root):
            self.assertEqual(self.prepare(outer, CHILD), outer)
            self.assertEqual(self.prepare(Path(outer) / "deeper", CHILD), outer)
            self.assertEqual(self.prepare(self.base, CHILD), "")

    def test_names_are_short_and_worded_ids_do_not_share_one(self):
        name = WRAPPER_COMMON.worker_temp_name
        self.assertEqual(name(ATTEMPT), "ab12cd34")
        self.assertNotEqual(name("att-cont-aaaaaaaaaaaaaaaa-1"), name("att-cont-bbbbbbbbbbbbbbbb-1"))
        self.assertRegex(name("att-cont-aaaaaaaaaaaaaaaa-1"), r"\A[0-9a-f]{8}\Z")
        self.assertEqual(self.prepare(self.base, None), "")   # a preview names no attempt

    def test_temp_inside_the_source_or_artifact_moves_outside(self):
        # The non-Git profile never grants a folder inside the source unless the
        # artifact root holds it, and a temp folder is never put in the artifacts.
        for inherited in (self.source / "tmp", self.source, self.source / "tmp" / ROOT_NAME,
                          self.artifact / "tmp", self.artifact):
            with self.subTest(inherited=str(inherited)):
                self.assertEqual(self.prepare(inherited), str(self.fallback / NAME))
        self.assertEqual(sorted(path.name for path in self.source.rglob("*")), [".agent_reports"])
        self.assertEqual(profiles.recordish_write_root(
            self.fallback / NAME, self.source.resolve(), self.artifact.resolve()),
            str((self.fallback / NAME).resolve()))

    def test_parent_link_gives_the_real_path(self):
        # TMPDIR reached through a link: the value is the folder the boundary
        # check judged, with the link resolved, so later link changes move nothing.
        (self.base / "a-worker").mkdir()
        (self.base / "current-tmp").symlink_to(self.base / "a-worker")
        path = self.prepare(self.base / "current-tmp")
        self.assertEqual(path, os.path.join(os.path.realpath(self.base / "a-worker"), NAME))
        self.assertEqual(os.path.realpath(path), path)
        self.assertEqual(self.prepare(path), path)

    def test_link_into_the_boundary_is_judged_by_its_real_path_first(self):
        # The boundary is judged before the link check: a first candidate that
        # is (or sits below) a link into the artifact or source root yields to
        # the next candidate, and the link stays as it is.
        (self.artifact / "kept").mkdir(mode=0o700)
        linked = self.base / "outside"
        linked.mkdir()
        (linked / ROOT_NAME).symlink_to(self.artifact / "kept")
        (self.base / "into-source").symlink_to(self.source)
        for inherited in (linked, self.base / "into-source"):
            with self.subTest(inherited=str(inherited)):
                self.assertEqual(self.prepare(inherited), os.path.join(os.path.realpath(self.fallback), NAME))
        self.assertTrue((linked / ROOT_NAME).is_symlink())
        self.assertEqual(sorted(path.name for path in self.source.rglob("*")), [".agent_reports", "kept"])

    def test_no_place_outside_the_boundary_keeps_the_inherited_temp(self):
        with mock.patch.object(WRAPPER_COMMON, "WORKER_TEMP_FALLBACK_BASE", self.source / "fallback"):
            self.assertEqual(self.prepare(self.source / "tmp"), "")
        self.assertEqual(sorted(path.name for path in self.source.rglob("*")), [".agent_reports"])

    def test_existing_loose_folder_is_refused_and_left_unchanged(self):
        for loose in (ROOT_NAME, NAME):
            with self.subTest(loose=loose):
                private(self.base / NAME)
                os.chmod(self.base / loose, 0o755)
                self.assertEqual(self.prepare(self.base), "")
                self.assertEqual(stat.S_IMODE(os.lstat(self.base / loose).st_mode), 0o755)
                os.chmod(self.base / loose, 0o700)

    def test_read_only_folder_is_refused(self):
        # A 0700 folder of this uid inside a read-only mount: access(W_OK) fails
        # with EROFS there, which an unprivileged fixture can only stand in for.
        target = private(self.base / NAME)
        real_access = os.access

        def read_only_mount(path, mode, *args, **kwargs):
            if Path(path) == target and mode & os.W_OK:
                return False
            return real_access(path, mode, *args, **kwargs)

        with mock.patch.object(WRAPPER_COMMON.os, "access", side_effect=read_only_mount):
            self.assertEqual(self.prepare(self.base), "")
        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o700)

    def test_writable_child_of_a_read_only_parent_is_taken(self):
        if os.geteuid() == 0:
            self.skipTest("root writes a read-only parent anyway")
        parent = self.base / "read-only-parent"
        parent.mkdir()
        private(parent / NAME)
        os.chmod(parent, 0o500)
        self.addCleanup(os.chmod, parent, 0o700)
        self.assertEqual(self.prepare(parent), str(parent / NAME))

    def test_new_folder_passes_the_same_check(self):
        previous = os.umask(0o277)
        try:
            self.assertEqual(self.prepare(self.base), "")
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(os.lstat(self.base / ROOT_NAME).st_mode), 0o500)

    def test_symlink_file_or_foreign_folder_is_never_adopted(self):
        target = self.base / "elsewhere"
        target.mkdir(mode=0o700)
        for name in (ROOT_NAME, NAME):
            with self.subTest(name=name):
                path = self.base / name
                path.symlink_to(target)
                self.assertEqual(self.prepare(self.base), "")
                self.assertEqual(os.listdir(target), [])
                path.unlink()
                path.write_text("file")
                self.assertEqual(self.prepare(self.base), "")
                path.unlink()
                path.mkdir(mode=0o700)
        foreign = os.lstat(self.base / NAME)
        # A network share that shows the folder under another uid.
        with mock.patch.object(WRAPPER_COMMON.os, "lstat",
                               return_value=os.stat_result((foreign.st_mode, *foreign[1:4], os.getuid() + 1, *foreign[5:]))):
            self.assertEqual(self.prepare(self.base), "")

    def test_unusable_base_keeps_the_inherited_temp(self):
        self.assertEqual(self.prepare(self.base / "missing"), "")
        self.assertEqual(WRAPPER_COMMON.worker_temp_environment(""), {})

    def test_environment_names_the_same_folder(self):
        path = self.prepare(self.base)
        self.assertEqual(WRAPPER_COMMON.worker_temp_environment(path),
                         {**{key: path for key in TEMP_KEYS}, "TMPPREFIX": f"{path}/zsh"})


class RecordedWorkerTempTest(_Boundary, unittest.TestCase):
    """Recovery reuses only the value the start sealed in its launch record."""

    def setUp(self):
        self.make_boundary()
        # Two folders of the same name, both acceptable: only the record tells them apart.
        for name in ("z-launcher-temp", "a-output"):
            (self.base / name).mkdir()
        self.recorded = self.prepare(self.base / "z-launcher-temp")
        self.same_name = self.prepare(self.base / "a-output")
        self.assertTrue(self.recorded and self.same_name)
        self.assertEqual(Path(self.recorded).name, Path(self.same_name).name)

    def recover(self, record, roots, **kwargs):
        return WRAPPER_COMMON.recorded_worker_temp_dir(
            record, roots, source_root=str(self.source), artifact_root=str(self.artifact), **kwargs)

    def test_recovery_takes_the_recorded_value_in_either_order(self):
        record = {"worker_temp_dir": self.recorded}
        for roots in ([str(self.artifact), self.same_name, self.recorded],
                      [str(self.artifact), self.recorded, self.same_name]):
            with self.subTest(roots=roots):
                self.assertEqual(self.recover(record, roots), self.recorded)

    def test_older_record_without_the_value_keeps_the_inherited_temp(self):
        self.assertEqual(self.recover({}, [str(self.artifact), self.recorded]), "")

    def test_value_outside_the_recorded_grant_is_not_used(self):
        self.assertEqual(self.recover({"worker_temp_dir": self.recorded},
                                      [str(self.artifact), self.same_name]), "")

    def test_recovery_makes_a_missing_folder_again_with_its_root(self):
        shutil.rmtree(Path(self.recorded).parent)
        self.assertEqual(self.recover({"worker_temp_dir": self.recorded}, [self.recorded], create=True), self.recorded)
        for folder in (Path(self.recorded).parent, Path(self.recorded)):
            self.assertEqual(stat.S_IMODE(os.lstat(folder).st_mode), 0o700)
        os.chmod(self.recorded, 0o755)   # what is there is never repaired
        self.assertEqual(self.recover({"worker_temp_dir": self.recorded}, [self.recorded], create=True), "")
        self.assertEqual(stat.S_IMODE(os.lstat(self.recorded).st_mode), 0o755)

    def test_recovery_check_makes_and_changes_nothing(self):
        # The recorded folder is gone but its parent is writable, so making it would succeed.
        missing = private(self.base / "gone").parent / NAME
        private(missing).rmdir()
        self.assertEqual(self.recover({"worker_temp_dir": str(missing)},
                                      [str(self.artifact), str(missing)]), "")
        self.assertFalse(os.path.lexists(missing))
        os.chmod(self.recorded, 0o755)
        self.assertEqual(self.recover({"worker_temp_dir": self.recorded},
                                      [str(self.artifact), self.recorded]), "")
        self.assertEqual(stat.S_IMODE(os.lstat(self.recorded).st_mode), 0o755)


class RecordedLinkTest(_Boundary, unittest.TestCase):
    """Recovery compares the recorded real path as written; it never resolves it again."""

    def setUp(self):
        self.make_boundary()
        # The start ran with TMPDIR=current-tmp -> a-worker; z-output holds a
        # same-named 0700 folder of this uid that the grant also holds.
        for name in ("a-worker", "z-output"):
            (self.base / name).mkdir()
        self.link = self.base / "current-tmp"
        self.link.symlink_to(self.base / "a-worker")
        self.recorded = self.prepare(self.link)
        self.other = self.prepare(self.base / "z-output")
        self.worker = os.path.join(os.path.realpath(self.base / "a-worker"), NAME)
        self.assertEqual(Path(self.other).name, Path(NAME).name)
        # The grant records resolved paths, resolved at the start.
        granted = str(Path(self.recorded).resolve())
        self.orders = ([str(self.artifact), granted, self.other],
                       [str(self.artifact), self.other, granted])

    def recover(self, record, roots):
        found = WRAPPER_COMMON.recorded_worker_temp_dir(
            record, roots, source_root=str(self.source), artifact_root=str(self.artifact))
        # The z-output folder is never chosen, by its name or through a link.
        if found:
            self.assertNotEqual(os.path.realpath(found), os.path.realpath(self.other), found)
        return found

    def relink(self, link, target):
        link.unlink()
        link.symlink_to(target)

    def test_start_records_the_real_path(self):
        self.assertEqual(self.recorded, self.worker)

    def test_parent_link_moved_after_the_start_keeps_the_recorded_folder(self):
        self.relink(self.link, self.base / "z-output")
        for roots in self.orders:
            with self.subTest(roots=roots):
                self.assertEqual(self.recover({"worker_temp_dir": self.recorded}, roots), self.worker)

    def test_recorded_path_that_now_holds_a_link_is_not_used(self):
        # a-worker itself becomes a link to z-output: the recorded string would
        # now name the other folder, so recovery keeps the inherited temp.
        (self.base / "a-worker").rename(self.base / "a-worker-moved")
        (self.base / "a-worker").symlink_to(self.base / "z-output")
        for roots in ([str(self.artifact), self.worker, self.other],
                      [str(self.artifact), self.other, self.worker]):
            with self.subTest(roots=roots):
                self.assertEqual(self.recover({"worker_temp_dir": self.worker}, roots), "")

    def test_record_naming_the_link_is_not_used(self):
        # A record holding the link-bearing string (as the previous head sealed
        # it) never follows the link to whichever folder it names now.
        through_link = str(self.link / NAME)
        self.relink(self.link, self.base / "z-output")
        for roots in (*self.orders, [str(self.artifact), through_link, self.worker, self.other]):
            with self.subTest(roots=roots):
                self.assertEqual(self.recover({"worker_temp_dir": through_link}, roots), "")

    def test_value_must_be_in_the_grant_as_written(self):
        # The grant names the same folder only through a link: not the same string.
        self.assertEqual(self.recover({"worker_temp_dir": self.worker},
                                      [str(self.artifact), str(self.link / NAME), self.other]), "")


class OneResolutionTest(_Boundary, unittest.TestCase):
    """The start resolves a candidate's parent once and uses that one string after it.

    Regression (2026-11-28 review): the boundary judged `current-tmp -> a-worker`,
    the parent link then moved to `z-output`, and a second `realpath` returned the
    z-output folder the boundary never judged.
    """

    def setUp(self):
        self.make_boundary()
        for name in ("a-worker", "z-output"):
            (self.base / name).mkdir()
        self.link = self.base / "current-tmp"
        self.link.symlink_to(self.base / "a-worker")
        self.worker = os.path.join(os.path.realpath(self.base / "a-worker"), NAME)
        self.other = self.base / "z-output" / NAME

    def judge(self, relink_after, link=None):
        """A boundary judge that records its argument and moves `link` to z-output
        right after call `relink_after` (0: never)."""
        link = link or self.link
        judged = []
        original = profiles.recordish_write_root

        def judge(raw, cwd, artifact):
            judged.append(raw)
            kept = original(raw, cwd, artifact)
            if len(judged) == relink_after:
                link.unlink()
                link.symlink_to(self.base / "z-output")
            return kept

        return mock.patch.object(profiles, "recordish_write_root", side_effect=judge), judged

    def test_boundary_judges_the_string_that_is_returned(self):
        resolved = []
        real_realpath = os.path.realpath

        def realpath(path, *args, **kwargs):
            resolved.append(os.fspath(path))
            return real_realpath(path, *args, **kwargs)

        patch, judged = self.judge(relink_after=0)
        with patch, mock.patch.object(os.path, "realpath", side_effect=realpath):
            path = self.prepare(self.link)
        self.assertEqual(path, self.worker)
        self.assertEqual(judged, [path])
        # The only resolution that passes through the link is the parent's, once.
        self.assertEqual([item for item in resolved if "current-tmp" in item], [str(self.link)])

    def test_parent_link_moved_after_the_boundary_check_is_not_followed(self):
        # z-output holds a same-named 0700 folder of this uid (the review's case),
        # no folder (a mkdir through the link would make one), or a 0755 folder
        # (an lstat through the link would refuse it).
        for other_mode in (0o700, None, 0o755):
            for made in (False, True):
                with self.subTest(other_mode=other_mode, made=made):
                    for folder in (Path(self.worker), self.other):
                        shutil.rmtree(folder.parent, ignore_errors=True)
                    self.link.unlink()
                    self.link.symlink_to(self.base / "a-worker")
                    if made:
                        private(Path(self.worker))
                    if other_mode is not None:
                        private(self.other)
                        os.chmod(self.other, other_mode)
                    patch, judged = self.judge(relink_after=1)
                    with patch:
                        path = self.prepare(self.link)
                    self.assertEqual(os.path.realpath(self.link), os.path.realpath(self.base / "z-output"))
                    self.assertEqual(path, self.worker)
                    self.assertEqual(judged, [path])
                    self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o700)
                    if other_mode is None:
                        self.assertFalse(os.path.lexists(self.other))
                    else:
                        self.assertEqual(stat.S_IMODE(os.lstat(self.other).st_mode), other_mode)

    def test_fallback_parent_is_resolved_once_too(self):
        # The first candidate lies inside the source; the fallback base is a
        # link that moves right after the fallback's boundary check.
        private(self.other)
        fallback_link = self.base / "fallback-link"
        fallback_link.symlink_to(self.base / "a-worker")
        self.enterContext(mock.patch.object(WRAPPER_COMMON, "WORKER_TEMP_FALLBACK_BASE", fallback_link))
        patch, judged = self.judge(relink_after=2, link=fallback_link)
        with patch:
            path = self.prepare(self.source / "tmp")
        self.assertEqual(os.path.realpath(fallback_link), os.path.realpath(self.base / "z-output"))
        self.assertEqual(path, self.worker)
        self.assertEqual(len(judged), 2)
        self.assertEqual(judged[-1], path)
        self.assertEqual(sorted(item.name for item in self.source.rglob("*")), [".agent_reports"])


def launch_environment(wrapper, harness, args, base, artifact_root):
    """The worker environment the shared launch path builds for a bound launch."""
    args.__dict__.update(
        review_output_binding=None, parent_slug="", parent_session_id="", dispatch_depth=2,
        execution_surface="registered-headless", registered_worker=True,
        fallback_hop="same-harness-headless", intensity="quick", capability_mode="dev",
        slug="fixture", attempt_id="att-fixture", parent_attempt_id="", worker_type="stage",
        assigned_contract="fixture", capability_owner="", owner_harness="",
        artifact_root=str(artifact_root), runtime_dir="", raw_data_dir="",
        report_bundle_root=None, route_id="", owner_route_binding=None, route_node="refs",
        agent_home=ROOT)
    return DISPATCH_MAIN.worker_environment(
        wrapper, args, harness=harness, jobs=base / "jobs.log",
        governor_root=base / "governor", reservation_token="", permission_env={},
        current_sandbox="fixture", supervised=False)


def bind_worker_temp(wrapper, worktree, artifact_root, attempt=ATTEMPT):
    """What the wrappers' shared step after naming the attempt leaves on `args`."""
    args = SimpleNamespace(worktree=str(worktree), artifact_root=str(artifact_root), command_attempt_id=attempt,
                           route_file=None)
    with mock.patch.multiple(wrapper, prepare_review_output_request=mock.DEFAULT, bind_stage_session=mock.DEFAULT), \
         mock.patch.object(wrapper.route_authority, "completion_gate", return_value=None):
        if DISPATCH_MAIN.registry_gates(wrapper, args, "start", agent_home=ROOT, jobs=Path("jobs.log")) is not None:
            raise AssertionError("the shared step refused the launch")
    return args


class LaunchBindingTest(unittest.TestCase):
    """The shared launch path gives all three harnesses the same folder."""

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {"TMPDIR": str(self.base)}))
        self.worktree = self.base / "docs"
        (self.worktree / ".agent_reports").mkdir(parents=True)
        self.route = write_route(self.base / "route.json", self.worktree, self.worktree / ".agent_reports")
        self.fallback = self.base / "fallback"
        self.fallback.mkdir()
        self.enterContext(mock.patch.object(WRAPPER_COMMON, "WORKER_TEMP_FALLBACK_BASE", self.fallback))

    def bind(self, wrapper, attempt=ATTEMPT):
        return bind_worker_temp(wrapper, self.worktree, self.worktree / ".agent_reports", attempt)

    def worker_env(self, wrapper, harness, args):
        return launch_environment(wrapper, harness, args, self.base, self.worktree / ".agent_reports")

    def test_every_harness_gives_the_worker_its_own_temp_and_tools_use_it(self):
        made = {"mktemp": ["mktemp", "-d"],
                "python": [sys.executable, "-c", "import tempfile; print(tempfile.mkdtemp())"],
                "node": ["node", "-e", "console.log(fs.mkdtempSync(require('os').tmpdir() + '/n-'))"]}
        if not shutil.which("node"):
            del made["node"]
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                wrapper = load_wrapper(harness)
                args = self.bind(wrapper)
                self.assertEqual(args.worker_temp_dir, str(self.base / NAME))
                env = self.worker_env(wrapper, harness, args)
                for key in TEMP_KEYS:
                    self.assertEqual(env[key], args.worker_temp_dir, key)
                self.assertEqual(env["TMPPREFIX"], args.worker_temp_dir + "/zsh")
                self.assertIn(Path(args.worker_temp_dir), adapter_default_roots(args))
                for tool, command in made.items():
                    path = subprocess.run(command, env=env, text=True, capture_output=True, check=True).stdout.strip()
                    self.assertEqual(os.path.dirname(path), args.worker_temp_dir, tool)
                with mock.patch.dict(os.environ, {key: env[key] for key in TEMP_KEYS}):
                    child = self.bind(wrapper, CHILD)
                    child_env = self.worker_env(wrapper, harness, child)
                self.assertEqual(child_env["TMPDIR"], str(self.base / CHILD_NAME))

    def test_a_preview_without_an_attempt_makes_no_folder(self):
        self.assertEqual(self.bind(load_wrapper("claude"), None).worker_temp_dir, "")
        self.assertFalse((self.base / ROOT_NAME).exists())

    def test_temp_inside_the_source_is_replaced_by_one_outside_value(self):
        inside = self.worktree / "tmp"
        with mock.patch.dict(os.environ, {"TMPDIR": str(inside)}):
            for harness in HARNESSES:
                with self.subTest(harness=harness):
                    wrapper = load_wrapper(harness)
                    args = self.bind(wrapper)
                    self.assertEqual(args.worker_temp_dir, str(self.fallback / NAME))
                    env = self.worker_env(wrapper, harness, args)
                    for key in TEMP_KEYS:
                        self.assertEqual(env[key], args.worker_temp_dir, key)
                    self.assertIn(Path(args.worker_temp_dir), adapter_default_roots(args))
        self.assertFalse(inside.exists())


class _CodexFixture:
    @classmethod
    def setUpClass(cls):
        cls.wrapper = load_wrapper("codex")

    def make_fixture(self, base):
        self.base = base
        self.cwd = self.base / "docs"
        (self.cwd / ".agent_reports").mkdir(parents=True)
        (self.base / "runtime").mkdir()
        (self.base / "state" / "heartbeats").mkdir(parents=True)
        self.route = write_route(self.base / "route.json", self.cwd, self.cwd / ".agent_reports")
        self.temp = self.prepare_temp(self.base)

    def prepare_temp(self, tmpdir):
        return WRAPPER_COMMON.prepare_worker_temp_dir(
            ATTEMPT, {"TMPDIR": str(tmpdir)}, source_root=str(self.cwd), artifact_root=str(self.cwd / ".agent_reports"))

    def args(self, kind, **extra):
        values = dict(
            worktree=str(self.cwd), artifact_root=str(self.cwd / ".agent_reports"),
            runtime_dir=str(self.base / "runtime"), nested_headless_network=False,
            agent_home=ROOT, dispatch_depth=1, route_id="rt-1", route_hash="sha256:1",
            attempt_id="att-1", command_attempt_id="att-1", jobs_path=self.base / "state/jobs.log",
            sandbox="workspace-write", repository_kind=kind, route_file=str(self.route),
            route_node="refs", resolved_model_settings={"source": "inherit", "context_window": "800000"},
            approval="inherit", worker_temp_dir=self.temp)
        values.update(extra)
        return SimpleNamespace(**values)

    def command(self, args):
        with mock.patch.object(dispatch_contract, "launch_repository_identity",
                               return_value=(str(self.cwd), args.repository_kind)), \
             mock.patch.object(profiles, "named_profiles_available", return_value=True):
            return self.wrapper.shell_command(args, self.base / "prompt", self.base / "log.jsonl")

    @staticmethod
    def profile_filesystem(command):
        argv = shlex.split(command.split(" < ")[0])
        for index, value in enumerate(argv):
            if value == "-c" and argv[index + 1].startswith(
                    "permissions." + profiles.RECORDISH_PROFILE_NAME + "="):
                import tomllib
                body = tomllib.loads("p=" + argv[index + 1].split("=", 1)[1])["p"]
                return body["extends"], body["filesystem"]
        raise AssertionError("no recordish profile in " + command)


class CodexGrantTest(_CodexFixture, unittest.TestCase):
    """Only the Codex non-Git profile changes: it gains exactly the temp folder."""

    def setUp(self):
        self.make_fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def test_non_git_exec_profile_grants_only_the_worker_temp(self):
        command = self.command(self.args("non-git"))
        self.assertIn(f"--add-dir {self.temp}", command)
        extends, filesystem = self.profile_filesystem(command)
        self.assertEqual(extends, ":read-only")
        self.assertEqual(filesystem[self.temp], "write")
        self.assertNotIn("/tmp", filesystem)
        self.assertNotIn(str(self.base), filesystem)

    def test_non_git_app_server_passes_the_worker_temp_as_a_write_root(self):
        command = self.command(self.args("non-git", resolved_completion_delivery="app-server-supervised"))
        self.assertIn(f"--writable-root {self.temp}", command)

    def test_temp_inside_the_source_is_granted_outside_with_one_value(self):
        # TMPDIR inside the source: the profile would drop that folder, so the
        # launch takes the outside fallback, and the four variables, exec's
        # --add-dir, the profile, App Server's --writable-root and the write
        # record all carry that one value.
        fallback = self.base / "fallback"
        fallback.mkdir()
        with mock.patch.object(WRAPPER_COMMON, "WORKER_TEMP_FALLBACK_BASE", fallback):
            temp = self.prepare_temp(self.cwd / "tmp")
        self.assertEqual(temp, str(fallback / NAME))
        args = self.args("non-git", worker_temp_dir=temp)
        exec_command = self.command(args)
        self.assertIn(f"--add-dir {temp}", exec_command)
        _extends, filesystem = self.profile_filesystem(exec_command)
        self.assertEqual(filesystem[temp], "write")
        self.assertFalse(any(path.startswith(str(self.cwd / "tmp")) for path in filesystem))
        app_server = self.command(self.args("non-git", worker_temp_dir=temp,
                                            resolved_completion_delivery="app-server-supervised"))
        self.assertIn(f"--writable-root {temp}", app_server)
        self.assertEqual(set(WRAPPER_COMMON.worker_temp_environment(temp).values()), {temp, f"{temp}/zsh"})
        self.assertIn(Path(temp), adapter_default_roots(args))
        self.assertFalse((self.cwd / "tmp").exists())

    def test_git_command_grants_the_same_folder(self):
        for flag, extra in (("--add-dir", {}),
                            ("--writable-root", {"resolved_completion_delivery": "app-server-supervised"})):
            with self.subTest(**extra):
                self.assertIn(f"{flag} {self.temp}", self.command(self.args("git", **extra)))


class LinkedTempOneValueTest(_CodexFixture, unittest.TestCase):
    """A TMPDIR reached through a link: every place gets the one real path the start judged."""

    def setUp(self):
        self.make_fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
        (self.base / "a-worker").mkdir()
        (self.base / "current-tmp").symlink_to(self.base / "a-worker")
        self.enterContext(mock.patch.dict(os.environ, {"TMPDIR": str(self.base / "current-tmp")}))
        self.real = os.path.join(os.path.realpath(self.base / "a-worker"), NAME)

    def test_start_passes_one_real_path_to_all_five_places(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                wrapper = self.wrapper if harness == "codex" else load_wrapper(harness)
                args = bind_worker_temp(wrapper, self.cwd, self.cwd / ".agent_reports")
                temp = args.worker_temp_dir
                self.assertEqual(temp, self.real)
                # 1. The four temp variables.
                env = launch_environment(wrapper, harness, args, self.base, self.cwd / ".agent_reports")
                self.assertEqual({key: env[key] for key in TEMP_KEYS}, {key: temp for key in TEMP_KEYS})
                # 2. The write roots the grant records.
                self.assertIn(temp, [str(root) for root in adapter_default_roots(args)])
                # 3. The sealed launch record.
                jobs = self.base / f"state-{harness}" / "jobs.log"
                jobs.parent.mkdir()
                jobs.touch()
                seal = SimpleNamespace(**{**args.__dict__, **dict(
                    replacement_input_argv=["--approval", "never"], jobs_path=jobs,
                    capability="autopilot-code", unit="", worker_mode="", qa="quick",
                    sandbox="workspace-write", permission_mode="sandboxed", launch_lifecycle="detached",
                    nested_headless_network=False, approval="never")})
                fragment = dispatch_replacement.seal_launch_input(seal, harness, "task")
                sealed = dispatch_replacement.launch_input(jobs, "att-fixture", {
                    "replacement_input_digest": fragment.split("replacement_input_digest=", 1)[1]})
                self.assertEqual(sealed["worker_temp_dir"], temp)
                if harness != "codex":
                    continue
                # 4. exec --add-dir and its profile; 5. App Server --writable-root.
                exec_command = self.command(self.args("non-git", worker_temp_dir=temp))
                self.assertIn(f"--add-dir {temp}", exec_command)
                self.assertEqual(self.profile_filesystem(exec_command)[1][temp], "write")
                app_server = self.command(self.args("non-git", worker_temp_dir=temp,
                                                    resolved_completion_delivery="app-server-supervised"))
                self.assertIn(f"--writable-root {temp}", app_server)
                for command in (exec_command, app_server):
                    self.assertNotIn("current-tmp", command)
        self.assertEqual(os.listdir(self.base / "a-worker"), [ROOT_NAME])


class AllowListTest(_Boundary, unittest.TestCase):
    """Claude's and OpenCode's rules name this attempt's folder, and nothing else changes."""

    def setUp(self):
        self.make_boundary()
        self.temp, self.other = self.prepare(self.base), self.prepare(self.base, CHILD)

    def claude(self, temp, **extra):
        wrapper = load_wrapper("claude")
        args = SimpleNamespace(**{**dict(
            worktree=str(self.source), artifact_root=str(self.artifact), agent_home=ROOT, worker_type="review",
            permission_mode="allowlist", worker_temp_dir=temp, _launch_permission_projection={
                "observation_only": False, "may_commit": False, "task_publish_scope": None}), **extra})
        return list(wrapper.resolve_permission_posture(args)["allowed_tools"])

    def opencode(self, temp):
        wrapper = load_wrapper("opencode")
        args = SimpleNamespace(runtime_dir="", raw_data_dir="", worker_temp_dir=temp, execution_access_grant=None)
        with mock.patch.dict(os.environ, {"OPENCODE_CONFIG_CONTENT": "{}"}):
            return wrapper.scoped_external_directory_config(
                str(self.artifact), None, wrapper._own_write_roots(args), agent_home=ROOT,
                worktree=str(self.source), selected_agent="build")

    def test_a_read_only_worker_gains_only_its_own_folder(self):
        self.assertEqual(self.claude(self.temp), [*self.claude(""), f"Edit(/{self.temp}/**)"])
        self.addCleanup(opencode_runtime.runtime_version.cache_clear)
        for version in ("1.19.0", "2.0.32"):
            with self.subTest(version=version), mock.patch.dict(os.environ, {"OPENCODE_RUNTIME_VERSION": version}):
                opencode_runtime.runtime_version.cache_clear()
                before, after = (opencode_runtime.opencode_permission_from_config(json.loads(self.opencode(temp)))
                                 for temp in ("", self.temp))
                rows = [opencode_runtime.opencode_permission_ordered_view(policy)["rules"] for policy in (before, after)]
                self.assertEqual([row for row in rows[1] if row not in rows[0]],
                                 [["external_directory", self.temp, "allow"],
                                  ["external_directory", self.temp + "/**", "allow"]])
                self.assertEqual([row for row in rows[0] if row not in rows[1]], [])
                self.assertEqual([opencode_runtime.opencode_permission_effect(after, "external_directory", path, "deny")
                                  for path in (self.temp + "/scratch.py", "/tmp/other/x", self.other + "/x")],
                                 ["allow", "deny", "deny"])

    def test_a_carried_list_names_this_attempts_folder_in_place_of_the_earlier_one(self):
        carried = self.claude(self.other)
        self.assertEqual(self.claude(self.temp, carried_allowed_tools=carried),
                         [*self.claude(""), f"Edit(/{self.temp}/**)"])

    def test_a_replacement_differs_from_its_predecessor_by_no_grant(self):
        def launch(harness, temp, allowed=None):
            allowed = temp if allowed is None else allowed
            applied = dispatch_replacement._applied_permissions(SimpleNamespace(
                worker_type="review", worktree=str(self.source), agent="build",
                **({"resolved_permission_posture": {"mode": "allowlist", "allowed_tools": self.claude(allowed)}}
                   if harness == "claude" else {"opencode_config_content": self.opencode(allowed)})))
            return {"harness": harness, "worktree": str(self.source), "worker_temp_dir": temp,
                    "applied_permissions": json.loads(json.dumps(applied))}

        pair = route_authority._granted_permission_pair
        for harness in ("claude", "opencode"):
            with self.subTest(harness=harness):
                self.assertEqual(*pair(launch(harness, self.other), launch(harness, self.temp)))
                self.assertEqual(*pair(launch(harness, ""), launch(harness, self.temp)))   # an earlier release's
                # Another attempt's folder, or a place that is no worker folder, is still a different grant.
                self.assertNotEqual(*pair(launch(harness, ""), launch(harness, self.temp, self.other)))
                self.assertNotEqual(*pair(launch(harness, ""), launch(harness, str(self.base))))


def require_native_codex(testcase):
    if sys.platform != "linux" or not shutil.which("codex"):
        testcase.skipTest("Codex CLI is unavailable")
    if os.environ.get("CODEX_PERMISSION_PROFILE") or b"codex-linux-sandbox" in Path("/proc/1/cmdline").read_bytes():
        testcase.skipTest("native Codex sandbox tests cannot nest inside an active Codex sandbox")
    if not profiles.named_profiles_available():
        testcase.skipTest("Codex CLI does not support named permission profiles")


class NativeNonGitTempTest(_CodexFixture, unittest.TestCase):
    """The real Codex OS sandbox with the profile the wrapper builds (no model call)."""

    def setUp(self):
        require_native_codex(self)
        # bubblewrap mounts a fresh /dev, so a /dev/shm fixture is invisible in the
        # sandbox; the non-Git profile never writes /tmp, so a /tmp fixture still
        # proves that only the granted folders are writable. A checkout on a
        # uid-mapping network share fails the owner check by design.
        self.make_fixture(Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="hearting-wt-", dir="/tmp"))))
        self.assertTrue(self.temp, "the fixture temp folder was not adopted")
        self.addCleanup(fixture_processes.reap, str(self.base))
        # Codex itself keeps lock folders in its own TMPDIR; keep them in the fixture.
        self.codex_tmp = self.base / "codex-tmp"
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.base / "home"),
                    "CODEX_HOME": str(self.base / "codex-home"), "TMPDIR": str(self.codex_tmp)}
        for key in ("HOME", "CODEX_HOME", "TMPDIR"):
            Path(self.env[key]).mkdir()

    def sandbox(self, script, *, temp):
        command = self.command(self.args("non-git", worker_temp_dir=temp))
        argv = shlex.split(command.split(" < ")[0])
        config = []
        for index, value in enumerate(argv):
            if value == "-c" and argv[index + 1].startswith(("default_permissions=", "permissions.")):
                config += ["-c", argv[index + 1]]
        env = {**self.env, **WRAPPER_COMMON.worker_temp_environment(temp)}
        # Without a worker temp the command sees no temp variable, as before the fix.
        inner = ["sh", "-c", script] if temp else [
            "env", *(f"-u{key}" for key in TEMP_KEYS), "sh", "-c", script]
        return subprocess.run(
            ["codex", "sandbox", "-P", profiles.RECORDISH_PROFILE_NAME, *config, "-C", str(self.cwd),
             "--", *inner], env=env, cwd=self.cwd, text=True, capture_output=True, timeout=60)

    PROBES = {
        # A child Codex wrapper's capability check (capability-map.sh mktemp).
        "codex-wrapper-preflight": f"{shlex.quote(str(ROOT))}/adapters/codex/bin/preflight.sh capability-info autopilot-design >/dev/null",
        # A Claude child's per-uid temp folder.
        "claude-bash-temp": f'd="${{CLAUDE_CODE_TMPDIR:-/tmp}}/claude-{os.getuid()}/probe-$$" && mkdir -p "$d" && rmdir "$d"',
        # OpenCode (Bun os.tmpdir()) and generic tools.
        "opencode-temp": 'd=$(mktemp -d) && rmdir "$d"',
        "zsh-here-document": "command -v zsh >/dev/null || exit 0; zsh -c 'cat <<X\nhere\nX\n'",
        "python-tempfile": 'python3 -c "import tempfile; tempfile.TemporaryFile().close()"',
    }

    def test_non_git_workers_can_write_temp_files(self):
        for name, script in self.PROBES.items():
            with self.subTest(probe=name):
                result = self.sandbox(script, temp=self.temp)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_without_the_worker_temp_the_same_probes_fail_read_only(self):
        result = self.sandbox(self.PROBES["opencode-temp"], temp="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Read-only file system", result.stderr)

    def test_slash_tmp_and_the_source_folder_stay_read_only(self):
        probe = f"/tmp/{ROOT_NAME}-erofs-probe-{os.getpid()}"
        self.addCleanup(lambda: os.path.lexists(probe) and os.unlink(probe))
        result = self.sandbox(f": > {shlex.quote(probe)}", temp=self.temp)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Read-only file system", result.stderr)
        self.assertFalse(os.path.lexists(probe))
        result = self.sandbox(f": > {shlex.quote(str(self.cwd / 'source.txt'))}", temp=self.temp)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.cwd / "source.txt").exists())


if __name__ == "__main__":
    unittest.main()
