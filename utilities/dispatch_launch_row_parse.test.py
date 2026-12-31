#!/usr/bin/env python3
"""A launch parses the rows it looks for, not the whole registry once per check.

The three wrappers run their real `--start` against a registry that also holds rows of other work.
How often those rows are parsed is the number of whole-registry parses one launch costs: it grew
with every check (16 for an owner start), so a large registry was slowed many times over.

Two looks still go over every row, because they refuse an attempt id held by two rows anywhere in the
registry, which no single line's text can show: `validate_owned_launch`, which reads only each row's
attempt id, and `exited_native_capacity` once a worker has already exited.

The second class holds the narrowed looks to the rows the full scans chose.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import collections, contextlib, importlib.util, io, tempfile, unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


V11 = _load("launch_row_parse_wrappers", "dispatch_adapters_v11.test.py")
import dispatch_contract as DC  # noqa: E402
import dispatch_contract_base  # noqa: E402
import dispatch_contract_launch  # noqa: E402
import dispatch_contract_registry  # noqa: E402
import dispatch_contract_rows  # noqa: E402
import dispatch_parent_completion  # noqa: E402
import dispatch_wrapper_common  # noqa: E402
import owner_route_binding  # noqa: E402

FILLER = 40
WHOLE_REGISTRY_LOOKS = ("validate_owned_launch:", "exited_native_capacity:")


def filler_rows():
    return "".join(
        f"2026-07-20T00:00:00Z\tdone\t/nowhere/filler-{n}\t/nowhere/filler-{n}\tfiller-{n}\t"
        "attempt_schema_version=2,dispatch_depth=1,worker_type=owner,transport=headless,"
        f"route_id=rt-filler{n:04d},route_hash=sha256:filler,route_node=one-shot,"
        f"attempt_id=att-filler{n:04d},parse_filler=1\n"
        for n in range(FILLER))


@contextlib.contextmanager
def counted_parses():
    """Count `parse_registry_metadata` calls on a filler row, by the function that asked."""
    real = dispatch_contract_base._registry_metadata_items
    callers = collections.Counter()

    def items(pipe):
        if "parse_filler=1" in pipe:
            frame, chain = sys._getframe(2), []
            while frame is not None and len(chain) < 3:
                if not frame.f_code.co_name.startswith("<"):
                    chain.append(f"{frame.f_code.co_name}:{frame.f_lineno}")
                frame = frame.f_back
            callers["<".join(chain)] += 1
        return real(pipe)

    with mock.patch.object(dispatch_contract_base, "_registry_metadata_items", items):
        yield callers


class LaunchRowParseTest(unittest.TestCase):
    def setUp(self):
        self.wrappers = V11.AdapterV11Test("setUp")
        self.wrappers.setUp()
        self.addCleanup(self.wrappers.tearDown)

    def start(self, harness, *, depth):
        """One real `--start`; the parses of the filler rows it made."""
        helper = self.wrappers
        with V11.owned_watcher_fixture() as (td, launched):
            root = Path(td); repo, art = helper.fixture(root); jobs = root / "jobs.log"; logs = root / "logs"
            fakebin = root / "bin"; fakebin.mkdir(); fake = fakebin / harness
            fake.write_text(V11.fake_shell(harness, "exec sleep 2\n", app_server=0)); fake.chmod(0o755)
            wrapper = helper.load_wrapper(harness)
            if depth == 1:
                jobs.write_text("")
                argv = ["dispatch-headless.py", "--start", "--worktree", str(repo), "--slug", "parse-owner",
                        "--capability", "autopilot-code", "--capability-mode", "dev", "--intensity", "standard",
                        "--dispatch-depth", "1", "--worker-type", "owner", "--unit", "_kernel/owner",
                        "--assigned-contract", "autopilot-code", "--owner-harness", harness,
                        "--jobs", str(jobs), "--log-dir", str(logs), "--prompt-text", "finite fixture",
                        "--attempt-id", V11.fixture_processes.unique_attempt_id("att-parse-owner"),
                        *V11.ADAPTERS[harness][1]]
                if harness != "opencode":
                    argv += ["--completion-delivery", "poll"]
            else:
                helper.seed_parent(jobs, repo, harness=harness)
                argv = ["dispatch-headless.py", *helper.command(harness, "start", repo, jobs, logs)[2:]]
            jobs.write_text(filler_rows() + jobs.read_text())
            env = {**os.environ, "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", ""),
                   "HOME": str(root / "home"), "AGENT_HOME": str(V11.ROOT), "AGENT_ARTIFACT_ROOT": str(art),
                   "AGENT_DISPATCH_JOBS": str(jobs),
                   "AGENT_MODEL_GOVERNOR_ROOT": str(art / ".runtime/model-worker-governor"),
                   "AGENT_RESOURCE_RUN_INDEX": str(root / "resource-index.json"),
                   "COMPUTE_HOSTS_CONFIG": str(root / "compute.yaml"), "OPENCODE_CONFIG_CONTENT": "{}",
                   "XDG_STATE_HOME": str(root / "state")}
            Path(env["HOME"]).mkdir()
            codex_home = Path(env["HOME"]) / ".codex"; codex_home.mkdir(); (codex_home / "auth.json").write_text("{}\n")
            claude_home = Path(env["HOME"]) / ".claude"; claude_home.mkdir()
            env.update(CODEX_HOME=str(codex_home), CLAUDE_CONFIG_DIR=str(claude_home))
            if depth == 2:
                env.update(AGENT_DISPATCH_CHILD="1", AGENT_DISPATCH_ATTEMPT_ID=V11.PARENT_FIXTURE)
            spawn = wrapper.spawn_claimed_attempt

            def retain_child(*args, **kwargs):
                result = spawn(*args, **kwargs); launched.append(result[0]); return result

            patches = [mock.patch.dict(os.environ, env, clear=True),
                       mock.patch.object(wrapper, "spawn_claimed_attempt", side_effect=retain_child),
                       mock.patch.object(wrapper, "reconcile_launch_lifecycle",
                                         return_value=wrapper.reconcile_launch_lifecycle(
                                             wrapper.DETACHED, {}, evidence={}))]
            for name, value in (("check_runtime_projection", 0), ("ensure_runtime_home_projection", None),
                                ("launch_summary_owner", {"summary_owner": "fixture"})):
                if hasattr(wrapper, name):
                    patches.append(mock.patch.object(wrapper, name, return_value=value))
            stream = io.StringIO()
            with contextlib.ExitStack() as stack:
                for patch in patches:
                    stack.enter_context(patch)
                with counted_parses() as callers, redirect_stdout(stream):
                    code = wrapper.main(argv)
            self.assertEqual(code, 0, stream.getvalue())
            self.assertIn("child_spawned=1", stream.getvalue())
            return callers

    def test_one_start_reads_the_other_rows_only_to_prove_ids_unique(self):
        for harness in V11.ADAPTERS:
            for depth in (1, 2):
                with self.subTest(harness=harness, depth=depth):
                    callers = dict(self.start(harness, depth=depth))
                    others = {chain: n for chain, n in callers.items()
                              if not any(name in chain for name in WHOLE_REGISTRY_LOOKS)}
                    self.assertEqual(others, {}, "a look for named rows parsed rows of other work")
                    self.assertLessEqual(max(callers.values(), default=0), FILLER, callers)  # once each


def row(pipe, *, status="done", worktree="/r/wt", slug="s"):
    return f"2026-01-01T00:00:00Z\t{status}\t{worktree}\t{worktree}\t{slug}\t{pipe}"


RUNTIME = "main_runtime_harness=claude,main_runtime_pid=7,main_runtime_pid_start=8,main_runtime_ns=ns"
FIRST = ("attempt_id=att-1,parent_attempt_id=att-root,route_id=rt-a,route_hash=ha,route_node=n1,"
         "worker_type=stage,dispatch_depth=2")
ODD_LINES = [
    row("attempt_id=att-root,worker_type=owner,dispatch_depth=1"),                 # an older row of the same id
    row(FIRST),
    row("attempt_id=att-10,parent_attempt_id=att-rootless,route_id=rt-a0"),       # att-1 is its beginning
    row(f"attempt_id=att-root,worker_type=owner,dispatch_depth=1,route_id=rt-a,route_hash=ha,"
        f"owner_route_id=rt-own,owner_route_hash=ho,{RUNTIME}"),
    row(FIRST),                                                                  # the same line twice
    row("attempt_id=att-x,attempt_id=att-1", worktree="/else"),                  # the last key wins: att-1
    row("attempt_id=att-1,attempt_id=att-y,parent_attempt_id=att-wrong", worktree="/else"),  # is att-y
    row("note=att-1,attempt_id=att-z", worktree="/else"),                        # only mentions it
    row("attempt_id=att-slug", slug="att-1", worktree="/else"),
    row("attempt_id=att-retry,automatic_retry_of=att-1", worktree="/else"),
    row("attempt_id=att-grandchild,parent_attempt_id=att-retry", worktree="/else"),
    row("attempt_id=att-chain,session_chain_id=chain-1", worktree="/else"),
    row("attempt_id=att-node,route_id=rt-b,route_hash=hb,route_node=n2", worktree="/else"),
    row("attempt_id=att-bound,owner_route_id=rt-b,owner_route_hash=hb,dispatch_depth=1", worktree="/else"),
    row("attempt_id=att-live,worker_type=owner", status="open", worktree="/else"),
    row("note=att-live,attempt_id=att-later", status="open", worktree="/else"),
    row("attempt_id=att-child,parent_attempt_id=att-root", worktree="/else"),
    "short\tline", "", "a\tb\tc\td\te\tf\tattempt_id=att-1", row("att-1 without equals"),
    row("legacy=2,route_id=rt-legacy,route_hash=hl", worktree="/else"),          # no attempt id at all
]
IDS = ("att-1", "att-10", "att-root", "att-retry", "att-live", "chain-1", "att-absent", "att", "", None)
FILTERED = (dispatch_contract_base, dispatch_contract_registry, dispatch_contract_launch,
            dispatch_contract_rows, DC, dispatch_parent_completion, dispatch_wrapper_common)


@contextlib.contextmanager
def every_line_parsed():
    """The scans as they were: no line is ruled out by its text."""
    with contextlib.ExitStack() as stack:
        for module in FILTERED:
            stack.enter_context(mock.patch.object(module, "line_may_hold", lambda line, value: True, create=True))
        yield


class NarrowedLookTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="row-looks-")
        self.addCleanup(temporary.cleanup)
        self.jobs = Path(temporary.name) / "jobs.log"
        self.jobs.write_text("\n".join(ODD_LINES) + "\n")
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("AGENT_DISPATCH_ATTEMPT_ID", None)

    def same(self, look):
        """``look`` answers alike with the lines narrowed and with every line parsed."""
        narrowed = look()
        with every_line_parsed():
            self.assertEqual(narrowed, look())
        return narrowed

    def test_launch_dependencies_pin_the_same_rows(self):
        node = {"id": "n2"}
        reads = [None, {"exact": False, "attempts": set(), "groups": set(), "nodes": [("rt-b", node)]},
                 {"exact": False, "attempts": {"att-z"}, "groups": {"chain-1"}, "nodes": []}]
        launching = [line.split("\t") for line in ODD_LINES if line.count("\t") == 5]
        launching.append(row("attempt_id=att-new,parent_attempt_id=att-root", worktree="/new").split("\t"))
        sizes = set()
        for limit in (16, 1000, 3):  # the shipped bound, never giving up, giving up at once
            with mock.patch.object(dispatch_contract_launch, "_SOUGHT_TEXTS_MAX", limit, create=True):
                for fields in launching:
                    for read in reads:
                        with self.subTest(limit=limit, pipe=fields[5], reads=bool(read)):
                            sizes.add(len(self.same(
                                lambda: DC._launch_dependencies(ODD_LINES, fields, (), read))))
        self.assertGreater(len(sizes), 3, "the fixture pins the same number of rows for every launch")

    def test_cancellation_routes_walk_the_same_rows(self):
        given = []

        def resolve(jobs, *, owner_attempt_id, registry_rows):
            given.append([meta for _fields, meta in registry_rows
                          if owner_attempt_id in (meta.get("attempt_id"), meta.get("parent_attempt_id"))])
            return None, "owner-route-binding-absent"

        def look(metadata):
            del given[:]
            routes = DC._launch_cancellation_routes(self.jobs, ODD_LINES, metadata)
            return routes, list(given)

        with mock.patch.object(owner_route_binding, "resolve_owner_route_lifecycle", resolve):
            routes, rows = self.same(lambda: look(DC.parse_registry_metadata(FIRST)))
            self.assertEqual(routes, (("rt-a", "ha"), ("rt-own", "ho")))  # the last att-root row
            self.assertEqual(len(rows[0]), 5)  # att-root's two rows and its children; att-10's is not one
            # No parent id: the walk has always taken the last row with no attempt id.
            routes, _rows = self.same(lambda: look({"attempt_id": "att-new"}))
            self.assertEqual(routes, (("rt-legacy", "hl"),))
            routes, _rows = self.same(lambda: look({"attempt_id": "att-new", "parent_attempt_id": "att-absent"}))
            self.assertEqual(routes, ())

    def test_one_id_looks_choose_the_same_rows(self):
        for attempt in IDS:
            with self.subTest(attempt=attempt):
                self.same(lambda: dispatch_contract_registry._foreground_row(ODD_LINES, attempt))
                probed = []
                with mock.patch.object(DC, "terminal_claim_observation",
                                       lambda jobs, route, owner: probed.append(owner)):
                    def claim_probes():
                        del probed[:]
                        DC.ensure_terminal_claim_absent(self.jobs, "rt-a", attempt)
                        return sorted(map(str, probed))
                    probes = self.same(claim_probes)
                if attempt == "att-1":
                    self.assertEqual(probes, ["att-1", "att-root"])  # att-y's parent is not ours

    def test_a_row_update_changes_the_same_line(self):
        for attempt in ("att-1", "att-10", "att-absent"):
            with self.subTest(attempt=attempt):
                def update():
                    self.jobs.write_text("\n".join(ODD_LINES) + "\n")
                    with mock.patch.object(dispatch_contract_rows, "validate_attempt_metadata"):
                        done = DC.annotate_attempt_row(self.jobs, attempt, {"input_sha256": "0" * 64})
                    return done, self.jobs.read_text()
                self.same(update)

    def test_parent_looks_choose_the_same_row(self):
        def walk(attempt):
            args = SimpleNamespace(dispatch_depth=2, parent_binding=SimpleNamespace(attempt_id=attempt))
            return dispatch_wrapper_common._retention_main_identity(self.jobs, args, "claude")

        for attempt in (*IDS[:-2], "att-child"):
            with self.subTest(attempt=attempt):
                self.same(lambda: walk(attempt))
        self.assertEqual(walk("att-child"), ("claude", "7", "8", "ns"))  # through att-root's last row
        self.assertIsNone(walk("att-1"))  # its last row (the doubled key) names no parent

        for attempt in IDS:
            with self.subTest(live=attempt):
                seen = []
                with mock.patch.object(dispatch_parent_completion, "supervisor_lease_is_held",
                                       lambda jobs, meta: seen.append(meta) or True):
                    def live():
                        del seen[:]
                        args = SimpleNamespace(parent_attempt_id=attempt, jobs=str(self.jobs))
                        return dispatch_parent_completion.parent_supervisor_is_live(args), list(seen)
                    answer, _metadata = self.same(live)
                self.assertEqual(answer, attempt == "att-live")

    def test_named_rows_are_the_full_parse_minus_rows_that_cannot_hold_the_value(self):
        parse = dispatch_contract_registry._RegistryParse
        for value in IDS:
            for key in ("attempt_id", "parent_attempt_id", "session_chain_id"):
                with self.subTest(value=value, key=key):
                    def chosen():
                        entries = parse().naming(ODD_LINES, value)
                        return len(entries), [(index, entry) for index, entry in enumerate(entries)
                                              if entry is not None and entry[1].get(key) == value]
                    self.same(chosen)


if __name__ == "__main__":
    unittest.main()
