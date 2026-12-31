#!/usr/bin/env python3
"""What the start command does side by side, or once instead of again, answers as it did one by one.

A start used to wait for each of its own checks in turn. These cases hold the parts that now run
beside each other or read less: the launch fence's route check, the wait for the governor's claim,
the registry reads, the source digest, the saved-rules read, the tool checks and the sign that the
worker's model is answering.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import collections, hashlib, importlib.util, json, tempfile, threading, time, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import dispatch_allocation as ALLOCATION  # noqa: E402
import dispatch_contract as DC  # noqa: E402
import dispatch_contract_governor as GOVERNOR  # noqa: E402
import dispatch_contract_launch as LAUNCH  # noqa: E402
import dispatch_registry_cache as CACHE  # noqa: E402
import route_authority  # noqa: E402
import worker_bootstrap  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Folder(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)


class LaunchFenceTest(Folder):
    """The route is checked before the gate opens; its refusal is raised only after."""

    def fence(self, gate, *, checks):
        fence = load("fence_under_test", "utilities/launch-fence.py")
        route = self.folder / "route.json"
        route.write_text("{}", encoding="utf-8")
        events = []

        def check(data, phase):
            events.append(("check", data))
            checks(len([e for e in events if e[0] == "check"]), route)

        real_read = os.read

        def read(fd, size):
            events.append(("gate", None))
            return real_read(fd, size)

        reader, writer = os.pipe()
        os.write(writer, gate)
        os.close(writer)
        with mock.patch.object(fence, "_check_route", check), mock.patch.object(fence.os, "read", read), \
                mock.patch.object(fence, "set_parent_death_signal"), \
                mock.patch.object(fence.os, "execvpe", side_effect=lambda *a: events.append(("exec", None))):
            try:
                code = fence._main(["--parent-pid", str(os.getppid()), "--gate-fd", str(reader),
                                    "--route-file", str(route), "--launch-phase", "start", "--", "true"])
            except ValueError as exc:
                code = str(exc)
        return code, [name for name, _data in events]

    def test_a_refusal_found_early_is_raised_once_the_gate_opens(self):
        def refuse(_count, _route):
            raise ValueError("launch-runtime-root-mismatch {}")
        self.assertEqual(self.fence(b"1", checks=refuse), ("launch-runtime-root-mismatch {}", ["check", "gate"]))

    def test_a_gate_that_never_opens_ends_as_it_did_whatever_the_check_found(self):
        def refuse(_count, _route):
            raise ValueError("launch-runtime-root-mismatch {}")
        self.assertEqual(self.fence(b"", checks=refuse), (70, ["check", "gate"]))

    def test_a_route_rewritten_after_its_check_is_checked_again(self):
        def rewrite(count, route):
            if count == 1:
                route.write_text('{"rewritten": 1}', encoding="utf-8")
        self.assertEqual(self.fence(b"1", checks=rewrite)[1], ["check", "gate", "check", "exec"])
        self.assertEqual(self.fence(b"1", checks=lambda *_a: None)[1], ["check", "gate", "exec"])

    def test_a_route_that_was_unreadable_or_bad_only_before_the_gate_is_not_refused(self):
        def bad_then_good(count, route):
            if count == 1:
                route.write_text('{"whole": 1}', encoding="utf-8")
                raise ValueError("route-half-written")
        self.assertEqual(self.fence(b"1", checks=bad_then_good)[1], ["check", "gate", "check", "exec"])
        real, reads = Path.read_bytes, []

        def unreadable_once(path):
            reads.append(path)
            if len(reads) == 1:
                raise OSError("stale file handle")
            return real(path)

        with mock.patch.object(Path, "read_bytes", unreadable_once):
            self.assertEqual(self.fence(b"1", checks=lambda *_a: None)[1], ["gate", "check", "exec"])


class ClaimWaitTest(Folder):
    TOKEN = "a" * 32

    def state(self, **parts):
        temporary = self.folder / "state.tmp"
        temporary.write_text(json.dumps({"reservations": {}, "claims": {}, **parts}), encoding="utf-8")
        os.replace(temporary, self.folder / "state.json")

    def test_the_governor_is_asked_once_its_file_no_longer_shows_the_token_waiting(self):
        self.state(reservations={self.TOKEN: {}})
        asked = []

        def governor(command, **_options):
            asked.append(command[command.index("--token") + 1])
            return {"state": "claimed", "claimant_pid": os.getpid(), "claimant_starttime": ""}

        timer = threading.Timer(.3, lambda: self.state(claims={self.TOKEN: {}}))
        timer.start()
        self.addCleanup(timer.join)
        began = time.monotonic()
        with mock.patch.object(GOVERNOR, "_governor_json", governor), \
                mock.patch.object(GOVERNOR, "_unreaped_exit_code", return_value=None), \
                mock.patch.object(GOVERNOR, "process_start_ticks", return_value=""), \
                mock.patch.object(GOVERNOR, "_validate_replica_reservation"), \
                mock.patch.object(GOVERNOR, "_return_governor_witness"):
            payload = GOVERNOR.wait_governor_reservation_claim(
                Path("/g"), self.folder, self.TOKEN, SimpleNamespace(pid=os.getpid()), timeout=20)
        self.assertEqual((payload["state"], asked), ("claimed", [self.TOKEN]))
        self.assertGreaterEqual(time.monotonic() - began, .25)

    def test_only_a_plainly_waiting_token_puts_the_question_off(self):
        look = GOVERNOR._StateFileLook(self.folder, self.TOKEN)
        self.assertFalse(look.still_unclaimed())   # no file
        self.state(reservations={self.TOKEN: {}})
        self.assertTrue(look.still_unclaimed())
        self.state(reservations={self.TOKEN: {}}, claims={self.TOKEN: {}})
        self.assertFalse(look.still_unclaimed())
        self.state()
        self.assertFalse(look.still_unclaimed())
        (self.folder / "state.json").write_text("{", encoding="utf-8")
        self.assertFalse(look.still_unclaimed())


class RegistryReadTest(Folder):
    ODD = ["", "\n", "a", "a\n", "a\nb", "\n\na\n\n", "x\u2028y\nz", "a\r\nb\r\n", "a\rb", "\x0bq\n", "\u00e9\n\ud55c\n"]

    def test_the_row_by_row_read_and_write_keep_the_plain_text(self):
        path = self.folder / "jobs.log"
        for text in (*(t.encode() for t in self.ODD), b"\xff\nok\n", b"cut\xe2\x80\nok"):
            path.write_bytes(text)
            with self.subTest(text=text):
                self.assertEqual(CACHE._plain_lines(path, "replace"),
                                 path.read_text(encoding="utf-8", errors="replace").splitlines())
        path.write_text("old\n", encoding="utf-8")
        lines = ["plain\trow", "한글\trow", ""]
        DC._atomic_registry_replace(path, lines)
        self.assertEqual(path.read_bytes(), ("\n".join(lines) + "\n").encode("utf-8"))

    def test_the_newest_lines_come_from_the_end_in_blocks_of_any_size(self):
        path = self.folder / "jobs.log"
        for block in (1, 2, 5, 1024):
            for text in self.ODD:
                path.write_bytes(text.encode())
                with self.subTest(block=block, text=text), mock.patch.object(ALLOCATION, "_TAIL_BLOCK", block):
                    self.assertEqual(list(ALLOCATION._newest_lines(path))[::-1], text.splitlines())
        self.assertEqual(list(ALLOCATION._newest_lines(self.folder / "none")), [])

    def test_recent_attempts_are_counted_as_a_walk_from_the_first_row_counts_them(self):
        rows = []
        for index in range(60):
            harness = ALLOCATION.HARNESSES[index * index % len(ALLOCATION.HARNESSES)]
            meta = (f"harness={harness},attempt_id=att-{index},attempt_schema_version=2,registered_worker=1,"
                    f"model_profile={'light' if index % 4 == 0 else 'deep'}")
            rows.append(f"t\tdone\tr\tw\ts\t{meta}" if index % 7 else "not a row")
        path = self.folder / "jobs.log"
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        for window in (1, 5, 13, 500):
            newest = {None: collections.deque(maxlen=window), "light": collections.deque(maxlen=window),
                      "other": collections.deque(maxlen=window)}
            for row in rows:
                if row != "not a row":
                    meta = dict(part.split("=") for part in row.split("\t")[5].split(","))
                    newest[None].append(meta["harness"])
                    newest["light" if meta["model_profile"] == "light" else "other"].append(meta["harness"])
            wanted = {key: {h: list(held).count(h) for h in ALLOCATION.HARNESSES} for key, held in newest.items()}
            for lines in (None, rows):
                self.assertEqual(ALLOCATION._attempt_counts_by_partition(
                    path, window=window, partitions=set(newest), lines=lines), wanted)

    def test_a_registry_nobody_else_wrote_to_is_not_searched_for_dependencies(self):
        lines = ["t\topen\tr\tw\ts\tattempt_id=att-1", "t\topen\tr\tw\ts2\tattempt_id=att-2"]
        fields = lines[0].split("\t")
        with mock.patch.object(LAUNCH, "_launch_dependencies", wraps=LAUNCH._launch_dependencies) as searched:
            self.assertTrue(LAUNCH._launch_inputs_kept("jobs", lines, list(lines), fields, (), None, None))
            searched.assert_not_called()
            changed = [lines[0] + ",launch_claimed=1", lines[1]]
            with mock.patch("dispatch_registry_archive.moved_only", return_value=False):
                self.assertFalse(LAUNCH._launch_inputs_kept("jobs", lines, changed, fields, (), None, None))
            self.assertEqual(searched.call_count, 2)

    def test_an_attempt_id_is_read_as_the_whole_parse_reads_it(self):
        for pipe in ("attempt_id=a", "x=1,attempt_id=a", "attempt_id=a,attempt_id=b,y=2", "prior_attempt_id=a",
                     "x=attempt_id=a", "", "attempt_id=", "attempt_id=a,prior_attempt_id=z", "attempt_id"):
            with self.subTest(pipe=pipe):
                self.assertEqual(DC.row_attempt_id(pipe), DC.parse_registry_metadata(pipe).get("attempt_id"))

    def test_a_row_registered_with_its_input_digest_is_not_written_again(self):
        import dispatch_headless_main as MAIN
        path = self.folder / "jobs.log"
        digest = hashlib.sha256(b"the task").hexdigest()
        path.write_text(f"t\topen\tr\tw\ts\tattempt_id=att-12345678,input_sha256={digest}\n", encoding="utf-8")
        wrapper, args = mock.Mock(DispatchContractError=DC.DispatchContractError), SimpleNamespace(attempt_id="att-12345678")
        MAIN.record_input_digest(wrapper, args, path, "the task")
        wrapper.annotate_attempt_row.assert_not_called()
        MAIN.record_input_digest(wrapper, args, path, "another task")
        wrapper.annotate_attempt_row.assert_called_once_with(
            path, "att-12345678", {"input_sha256": hashlib.sha256(b"another task").hexdigest()})


class SourceDigestTest(Folder):
    @staticmethod
    def plain(activation, path, digest, label, stack):
        """The digest's own definition: every path resolved afresh."""
        try:
            key = str(path.resolve(strict=False))
        except RuntimeError:
            return digest.update(b"C\0" + label.encode() + b"\0")
        if key in stack:
            return digest.update(b"C\0" + label.encode() + b"\0")
        stack.add(key)
        if path.is_symlink():
            digest.update(b"L\0" + label.encode() + b"\0" + os.readlink(path).encode())
            if Path(key).exists():
                SourceDigestTest.plain(activation, Path(key), digest, label + "@target", stack)
        elif path.is_file():
            digest.update(b"F\0" + label.encode() + b"\0" + path.read_bytes())
        elif path.is_dir():
            digest.update(b"D\0" + label.encode() + b"\0")
            for child in sorted(path.iterdir(), key=lambda item: item.name):
                if child.name not in activation._IGNORE_NAMES:
                    SourceDigestTest.plain(activation, child, digest, f"{label}/{child.name}", stack)
        stack.remove(key)

    def test_links_resolved_once_give_the_same_digest(self):
        sys.path.insert(0, str(ROOT / "tools/install"))
        self.addCleanup(sys.path.remove, str(ROOT / "tools/install"))
        import runtime_activation as activation
        root = self.folder / "tree"
        (root / "a/b").mkdir(parents=True)
        (root / "c/zz").mkdir(parents=True)
        (root / "a/f").write_text("text", encoding="utf-8")
        for name, target in {"up": "..", "self": ".", "whole": str(root / "a"), "gone": "no/such/../thing",
                             "deep": "c/../a/b/../f", "file": "a/f", "through": "whole/b/../f",
                             "past-file": "a/f/../b", "loop": "loop", "one": "two", "two": "one",
                             "into-loop": "loop/x", "a/b/cc": "../../c", "c/back": "../a",
                             "c/zlink": str(root / "c/zz"), "outside": "/etc/hostname"}.items():
            os.symlink(target, root / name)
        wanted = hashlib.sha256()
        for child in sorted(root.iterdir(), key=lambda item: item.name):
            self.plain(activation, child, wanted, child.name, set())
        self.assertEqual(activation._tree_digest(root), wanted.hexdigest())


class SideBySideTest(Folder):
    def test_the_saved_rules_read_ahead_answer_only_the_same_request(self):
        task = self.folder / "task.md"
        task.write_text("Read one file.", encoding="utf-8")
        args = SimpleNamespace(prompt_file=str(task), prompt_text=None, worker_type="support", unit="general/explore",
                               worktree=str(self.folder), route_file=None, attempt_id="att-12345678", completion_gate=None)
        reads = []

        def read(cmd, context, *_rest):
            reads.append(cmd)
            return f"answer {len(reads)}"

        with mock.patch.object(worker_bootstrap, "_read_memory", read):
            worker_bootstrap.read_memory_ahead(args, {})
            self.assertIn("answer 1", worker_bootstrap.unit_bootstrap_prompt(args, "Read one file.", {}))
            self.assertEqual(len(reads), 1)
            self.assertIn("answer 2", worker_bootstrap.unit_bootstrap_prompt(args, "Read one file.", {}))   # taken once
            worker_bootstrap.read_memory_ahead(args, {})
            args.unit = "qa/code-review"
            self.assertIn("answer 4", worker_bootstrap.unit_bootstrap_prompt(args, "Read one file.", {}))
            self.assertNotEqual(reads[2], reads[3])
        worker_bootstrap._MEMORY_AHEAD.clear()

    def test_the_installed_tools_are_asked_together_and_listed_in_order(self):
        readiness = load("readiness_under_test", "utilities/dispatch-readiness.py")
        barrier = threading.Barrier(3, timeout=20)

        def evaluate(args):
            barrier.wait()   # passes only when all three are asked at once
            return {"child_harness": args.child_harness, "status": "supported"}

        with mock.patch.object(readiness.NESTED, "evaluate", evaluate), \
                mock.patch.dict(os.environ, {"AGENT_DISPATCH_DEPTH": "0"}):
            found = readiness.generate(worktree=self.folder, jobs=self.folder / "jobs.log",
                                       owner_harnesses=["claude"], child_harnesses=["opencode", "claude", "codex"])
        self.assertEqual([row["child_harness"] for row in found["tuples"]], ["opencode", "claude", "codex"])

    def test_a_capability_is_looked_up_once_and_still_refused(self):
        for harness in ("codex", "opencode"):
            wrapper = load(f"{harness}_wrapper_under_test", f"adapters/{harness}/bin/dispatch-headless.py")
            check = getattr(wrapper, "validate_dispatch_inputs", None) or wrapper.validate_dispatch_metadata
            with self.subTest(harness=harness), mock.patch.object(wrapper.subprocess, "run", return_value=
                    SimpleNamespace(returncode=64, stdout="", stderr="")) as run, mock.patch.object(wrapper, "fail", return_value=64) as fail:
                self.assertEqual(check(SimpleNamespace(capability="no-such", capability_mode="dev", worker_mode=None)), 64)
                self.assertEqual(run.call_count, 1)
                fail.assert_called_once_with("invalid-dispatch-capability", 64, capability="no-such")


class OpenCodeLaunchTest(Folder):
    def setUp(self):
        super().setUp()
        self.wrapper = load("opencode_launch_under_test", "adapters/opencode/bin/dispatch-headless.py")

    def test_the_projection_is_checked_for_the_version_this_launch_found(self):
        found = threading.Event()

        def probe():
            found.wait(timeout=20)
            return (2, 0, 32)

        with mock.patch.dict(os.environ, {"OPENCODE_RUNTIME_VERSION": "1.19.0"}), \
                mock.patch.object(self.wrapper.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            check = self.wrapper.WRAPPER_COMMON.Beside(
                self.wrapper.run_projection_check, str(self.folder), self.wrapper.WRAPPER_COMMON.Beside(probe))
            run.assert_not_called()
            found.set()
            self.assertEqual(self.wrapper.check_runtime_projection(str(self.folder), check), 0)
        self.assertEqual(run.call_args.kwargs["env"]["OPENCODE_RUNTIME_VERSION"], "2.0.32")

    def test_a_registry_that_cannot_be_read_only_leaves_the_guess_out(self):
        settings = {"model": "p/m", "context_window": "100"}
        self.assertIsNone(self.wrapper.last_applied_limits(self.folder / "none.log", settings))


class AnswerSignTest(Folder):
    THINKING = {"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 50, "estimated_tokens_delta": 50}

    def test_thinking_that_is_being_counted_is_an_answer_and_other_system_lines_are_not(self):
        self.assertTrue(route_authority.answers_launch(self.THINKING))
        for event in ({**self.THINKING, "estimated_tokens": 0}, {"type": "system", "subtype": "init"},
                      {"type": "system", "subtype": "hook_response"}, {"type": "system"}):
            with self.subTest(event=event):
                self.assertFalse(route_authority.answers_launch(event))

    def test_a_worker_that_dies_at_its_limit_before_thinking_is_still_caught(self):
        import dispatch_wrapper_common as COMMON
        log = self.folder / "log.jsonl"
        log.write_text(json.dumps({"type": "system", "subtype": "init"}) + "\nClaude AI usage limit reached|1798700000\n",
                       encoding="utf-8")
        dead = SimpleNamespace(pid=1, poll=lambda: 1, returncode=1)
        self.assertIsNotNone(COMMON.watch_early_death(dead, log, 5))
        log.write_text(json.dumps(self.THINKING) + "\n", encoding="utf-8")
        began = time.monotonic()
        self.assertIsNone(COMMON.watch_early_death(SimpleNamespace(pid=1, poll=lambda: None, returncode=None), log, 20))
        self.assertLess(time.monotonic() - began, 5)


if __name__ == "__main__":
    unittest.main()
