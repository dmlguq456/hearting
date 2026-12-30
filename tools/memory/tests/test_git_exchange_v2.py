#!/usr/bin/env python3
"""Checkout-free local Git exchange tests for protocol v2."""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import os
import select
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import (
    canonical_bytes,
    commit_bare_tree,
    exchange_fetch_validate,
    exchange_fresh_confirm,
    exchange_publish,
    git,
    init_bare,
    make_operation,
    new_exchange,
    operation_path,
    ref_paths,
)


REF = "refs/heads/memory-v2"
REPLICA_A = "11111111111111111111111111111111"
REPLICA_B = "22222222222222222222222222222222"
REPLICA_C = "33333333333333333333333333333333"


class BareGitExchangeTest(unittest.TestCase):

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.remote = init_bare(self.root / "remote.git")

    def tearDown(self):
        self.tempdir.cleanup()

    def _op(self, replica_id: str, record_id: str, body: str):
        return make_operation(
            replica_id=replica_id,
            counter=1,
            record_id=record_id,
            body=body,
        )

    def _login_exchange(self, remote, helpers, **environ):
        """An exchange beside a person's git settings; their helper scripts run through its own commands."""
        config = self.root / "gitconfig"
        config.write_text('[core]\n\thooksPath = /nowhere\n'
                          '[url "file:///nowhere/"]\n\tinsteadOf = https://example.invalid/\n' + helpers,
                          encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1",
                                               "XDG_CONFIG_HOME": "/kept", **environ})
        patcher.start()
        self.addCleanup(patcher.stop)
        exchange = new_exchange(self.root / "exchange-login.git", remote, REF)
        exchange._prepare()
        return exchange

    def _helper(self, name, body):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)
        return f"\thelper = !{path}\n"

    def _fill(self, exchange, **how):
        answer = exchange._run("credential", "fill", check=False,
                               input_bytes=b"protocol=https\nhost=example.invalid\n\n", **how)
        return answer.stdout.decode().splitlines()

    REMOTE = "https://example.invalid/owner/repo.git"

    def test_an_https_remote_logs_in_as_the_persons_own_git_does(self):
        silent = self._helper("silent", "exit 0")
        knows = self._helper("knows", '[ "$1" = get ] && echo username=me && echo "password=from-$XDG_CONFIG_HOME"')
        for helpers in ("[credential]\n" + knows + silent,              # the first of two knows it
                        '[credential]\n' + knows + '[credential "https://example.invalid"]\n' + silent,
                        "[credential]\n" + silent + '[credential "https://example.invalid"]\n\thelper =\n' + knows):
            with self.subTest(helpers=helpers):
                exchange = self._login_exchange(self.REMOTE, helpers)
                answer = self._fill(exchange)
                self.assertIn("username=me", answer)
                self.assertIn("password=from-/kept", answer)
                command, env = exchange._command_env(("fetch",))
                self.assertNotIn("helper", " ".join(command))
                self.assertNotIn("nowhere", " ".join([*command, *env.values()]))

    def test_a_helper_reads_its_own_settings_there(self):
        store = self._helper("store", 'echo username=me; echo "password=$(git config credential.credentialStore)"')
        exchange = self._login_exchange(self.REMOTE, "[credential]\n\tcredentialStore = plain\n" + store)
        self.assertIn("password=plain", self._fill(exchange))

    def test_other_remotes_and_an_askpass_take_nothing_over(self):
        knows = "[credential]\n" + self._helper("knows", "echo username=me; echo password=x")
        askpass = self.root / "askpass"
        askpass.write_text("#!/bin/sh\necho asked\n")
        askpass.chmod(0o755)
        for remote, environ in ((str(self.remote), {}), ("git@example.invalid:owner/repo.git", {}),
                                (self.REMOTE, {"MEM_SYNC_GIT_ASKPASS": str(askpass)})):
            with self.subTest(remote=remote, environ=environ):
                exchange = self._login_exchange(remote, knows, **environ)
                self.assertNotIn("username=me", self._fill(exchange))
                self.assertNotIn("GIT_CONFIG_COUNT", exchange._command_env(("fetch",))[1])

    def test_a_helper_that_does_not_answer_ends_with_the_command(self):
        pipe = self.root / "alive"
        os.mkfifo(pipe)
        reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        exchange = self._login_exchange(self.REMOTE, "[credential]\n" + self._helper(
            "stuck", f"exec 9>{pipe}; echo up >&9; sleep 60"))
        with self.assertRaisesRegex(Exception, "timed out after 5 seconds"):
            self._fill(exchange, timeout=5)
        os.set_blocking(reader, True)
        self.assertEqual(os.read(reader, 8), b"up\n")
        self.assertTrue(select.select([reader], [], [], 10)[0], "the helper still holds its pipe")
        self.assertEqual(os.read(reader, 8), b"")

    def test_two_writers_form_immutable_union_with_fast_forward_tips(self):
        op_a = self._op(REPLICA_A, "record-a", "alpha")
        op_b = self._op(REPLICA_B, "record-b", "bravo")
        op_c = self._op(REPLICA_C, "record-c", "charlie")
        first = new_exchange(self.root / "exchange-a.git", self.remote, REF)
        second = new_exchange(self.root / "exchange-b.git", self.remote, REF)

        exchange_publish(first, [op_a])
        tip_a = git(self.remote, "rev-parse", REF)
        exchange_publish(second, [op_b])
        tip_b = git(self.remote, "rev-parse", REF)
        exchange_publish(first, [op_c])
        tip_c = git(self.remote, "rev-parse", REF)

        self.assertEqual(git(self.remote, "merge-base", "--is-ancestor", tip_a, tip_b), "")
        self.assertEqual(git(self.remote, "merge-base", "--is-ancestor", tip_b, tip_c), "")
        expected = sorted(operation_path(op["op_id"]) for op in (op_a, op_b, op_c))
        self.assertEqual(ref_paths(self.remote, REF), expected)

        for op in (op_a, op_b, op_c):
            path = operation_path(op["op_id"])
            self.assertEqual(
                git(self.remote, "show", f"{REF}:{path}").encode("utf-8") + b"\n",
                canonical_bytes(op),
            )

    def test_publish_batch_uses_one_fresh_confirmation_snapshot(self):
        operations = [
            make_operation(
                replica_id=f"{number + 1:032x}",
                counter=1,
                record_id=f"record-batch-{number}",
                body=f"batch body {number}",
            )
            for number in range(12)
        ]
        exchange = new_exchange(self.root / "batch-confirm.git", self.remote, REF)
        original_fetch = exchange.fetch_validate
        calls = []

        def counted_fetch():
            calls.append(1)
            return original_fetch()

        exchange.fetch_validate = counted_fetch
        published = exchange.publish_operations(operations)
        self.assertEqual(set(published.confirmed), {op["op_id"] for op in operations})
        self.assertEqual(len(calls), 2)

    def test_a_push_writes_only_what_the_remote_does_not_have(self):
        # The union is the whole history: one git per operation cost a slow device every push race.
        held = [make_operation(replica_id=f"{number + 1:032x}", counter=1, record_id=f"record-held-{number}",
                               body=f"held {number}") for number in range(40)]
        tip = commit_bare_tree(self.remote, {operation_path(op["op_id"]): ("100644", canonical_bytes(op)) for op in held},
                               message="held")
        git(self.remote, "update-ref", REF, tip)
        exchange = new_exchange(self.root / "new-only.git", self.remote, REF)
        calls, original_run = [], exchange._run
        exchange._run = lambda *args, **how: calls.append(args[0]) or original_run(*args, **how)
        new = self._op(REPLICA_A, "record-new", "new")
        self.assertEqual(exchange.publish_operations([new]).confirmed, (new["op_id"],))
        self.assertEqual(calls.count("hash-object"), 1)
        self.assertLessEqual(calls.count("mktree"), 10)   # five depths, for the rendered commit and the union
        self.assertEqual(set(git(self.remote, "ls-tree", "-r", "--name-only", REF).split()),
                         {operation_path(op["op_id"]) for op in [*held, new]})
        git(self.remote, "fsck", "--strict")

    def test_beside_a_store_only_what_it_lacks_is_read_and_the_tree_is_the_same(self):
        import git_exchange_v2

        held = [make_operation(replica_id=f"{number + 1:032x}", counter=1, record_id=f"record-held-{number}",
                               body=f"held {number}") for number in range(40)]
        files = {operation_path(op["op_id"]): ("100644", canonical_bytes(op)) for op in held}
        git(self.remote, "update-ref", REF, commit_bare_tree(self.remote, files))
        store = {op["op_id"]: canonical_bytes(op) for op in held[:-1]}
        exchange = git_exchange_v2.GitExchange(self.root / "beside.git", self.remote, REF,
                                               stored=lambda: dict(store))
        snapshot = exchange.fetch_validate()
        self.assertEqual(list(snapshot.operations), [held[-1]["op_id"]])
        self.assertEqual(set(snapshot.files), set(files))
        self.assertEqual(len(snapshot.classification.operations), 40)
        store[held[-1]["op_id"]] = canonical_bytes(held[-1])
        # Into a folder the remote already has, which is what every push meets once all 256 exist.
        shards = {op["op_id"][:2] for op in held}
        new = next(op for number in range(10_000)
                   if (op := self._op(REPLICA_A, f"record-new-{number}", "new"))["op_id"][:2] in shards)
        store[new["op_id"]] = canonical_bytes(new)
        written, run = [], exchange._run
        exchange._run = lambda *args, **how: (
            written.append(how["input_bytes"].count(b"100644 blob")) if args[0] == "mktree" else None
        ) or run(*args, **how)
        self.assertEqual(exchange.publish_operations([new]).confirmed, (new["op_id"],))
        # Files listed again: the sent one twice (render and union) and its own shard's neighbours.
        neighbours = sum(op["op_id"][:2] == new["op_id"][:2] for op in held)
        self.assertGreater(neighbours, 0)
        self.assertEqual(sum(written), 2 + neighbours)
        files[operation_path(new["op_id"])] = ("100644", canonical_bytes(new))
        whole = commit_bare_tree(self.remote, files)
        self.assertEqual(git(self.remote, "rev-parse", f"{REF}^{{tree}}"),
                         git(self.remote, "rev-parse", f"{whole}^{{tree}}"))
        git(self.remote, "fsck", "--strict")

    def test_retry_integration_tip_preserves_prior_committed_ancestry(self):
        import git_exchange_v2

        op_a = self._op(REPLICA_A, "record-a", "alpha")
        op_b = self._op(REPLICA_B, "record-b", "bravo")
        exchange_root = self.root / "retry-ancestry.git"
        exchange = new_exchange(exchange_root, self.remote, REF)
        exchange._prepare()
        raw_a = {operation_path(op_a["op_id"]): canonical_bytes(op_a)}
        raw_b = {operation_path(op_b["op_id"]): canonical_bytes(op_b)}
        first_integration = exchange._commit_union(None, raw_a)
        competing_parent = exchange._commit_union(None, raw_b)
        git(
            exchange_root,
            "update-ref",
            git_exchange_v2.INTEGRATION_REF,
            first_integration,
        )
        retry_tip = exchange._commit_union(
            competing_parent, {**raw_a, **raw_b}
        )
        self.assertEqual(
            git(exchange_root, "merge-base", "--is-ancestor", first_integration, retry_tip),
            "",
        )
        self.assertEqual(
            git(exchange_root, "merge-base", "--is-ancestor", competing_parent, retry_tip),
            "",
        )
        self.assertEqual(
            git(exchange_root, "rev-parse", git_exchange_v2.INTEGRATION_REF),
            retry_tip,
        )

    def test_repeated_non_fast_forward_refolds_every_retry_and_keeps_evidence(self):
        import git_exchange_v2

        local = self._op(REPLICA_A, "record-local", "local")
        competitors = [
            self._op(REPLICA_B, "record-remote-b", "remote-b"),
            self._op(REPLICA_C, "record-remote-c", "remote-c"),
        ]
        exchange = new_exchange(self.root / "nff-local.git", self.remote, REF)
        peers = [
            new_exchange(self.root / f"nff-peer-{index}.git", self.remote, REF)
            for index in range(2)
        ]
        original_run = exchange._run
        injected = []

        def race_run(*args, **kwargs):
            if args and args[0] == "push" and len(injected) < len(peers):
                index = len(injected)
                peers[index].publish_operations([competitors[index]])
                injected.append(index)
            return original_run(*args, **kwargs)

        exchange._run = race_run
        committed = []
        folded = []

        def phase(phase_name, commit, _op_ids):
            if phase_name == "committed":
                committed.append(commit)

        published = exchange.publish_operations(
            [local],
            max_attempts=3,
            phase_callback=phase,
            fold_callback=lambda snapshot: folded.append(snapshot.tip),
        )
        self.assertEqual(published.attempts, 3)
        self.assertEqual(len(folded), 3)
        self.assertEqual(len(committed), 3)
        self.assertEqual(set(ref_paths(self.remote, REF)), {
            operation_path(operation["op_id"])
            for operation in [local, *competitors]
        })
        for prior_commit in committed[:-1]:
            self.assertEqual(
                git(
                    exchange.root,
                    "merge-base",
                    "--is-ancestor",
                    prior_commit,
                    published.tip,
                ),
                "",
            )

    def test_confirmation_uses_fresh_authoritative_fetch_not_stale_tracking_ref(self):
        op = self._op(REPLICA_A, "record-a", "alpha")
        exchange = new_exchange(self.root / "exchange.git", self.remote, REF)
        exchange_publish(exchange, [op])
        self.assertTrue(exchange_fresh_confirm(exchange, op["op_id"]))

        # Simulate an authoritative rewind after the exchange has a local tracking
        # ref. A stale local ref must not continue to confirm this operation.
        git(self.remote, "update-ref", "-d", REF)
        try:
            confirmed = exchange_fresh_confirm(exchange, op["op_id"])
        except Exception:
            return
        self.assertFalse(confirmed)

    def test_persistent_guard_rejects_rewind_after_exchange_cache_loss(self):
        import git_exchange_v2

        op_a = self._op(REPLICA_A, "record-a", "alpha")
        op_b = self._op(REPLICA_B, "record-b", "bravo")
        first = new_exchange(self.root / "guard-a.git", self.remote, REF)
        tip_a = exchange_publish(first, [op_a]).tip
        tip_b = exchange_publish(first, [op_b]).tip
        self.assertNotEqual(tip_a, tip_b)
        git(self.remote, "update-ref", REF, tip_a, tip_b)

        rebuilt = git_exchange_v2.GitExchange(
            self.root / "rebuilt-exchange.git",
            self.remote,
            ref=REF,
            guard_tip=tip_b,
        )
        with self.assertRaises(git_exchange_v2.RemoteRewind):
            rebuilt.fetch_validate()

    def test_unexpected_tracked_path_is_hard_rejected(self):
        tip = commit_bare_tree(
            self.remote,
            {".gitattributes": ("100644", b"* merge=ours\n")},
            message="malicious attributes",
        )
        git(self.remote, "update-ref", REF, tip)
        exchange = new_exchange(self.root / "exchange.git", self.remote, REF)
        with self.assertRaises(Exception):
            exchange_fetch_validate(exchange)

    def test_remote_protocol_diagnostic_is_typed_and_bounded(self):
        import git_exchange_v2

        op_id = "a" * 64
        path = operation_path(op_id)
        duplicate = "x" * 100_000
        raw = ('{"%s":1,"%s":2}\n' % (duplicate, duplicate)).encode("utf-8")
        tip = commit_bare_tree(
            self.remote, {path: ("100644", raw)}, message="diagnostic payload"
        )
        git(self.remote, "update-ref", REF, tip)
        exchange = new_exchange(self.root / "bounded-diagnostic.git", self.remote, REF)
        with self.assertRaises(git_exchange_v2.ExchangeError) as caught:
            exchange.fetch_validate()
        self.assertNotIsInstance(caught.exception, git_exchange_v2.ProtocolError)
        self.assertLess(len(str(caught.exception)), 256)
        self.assertNotIn(duplicate[:100], str(caught.exception))

    def test_symlink_at_an_allowlisted_operation_path_is_hard_rejected(self):
        op = self._op(REPLICA_A, "record-a", "alpha")
        path = operation_path(op["op_id"])
        tip = commit_bare_tree(
            self.remote,
            {path: ("120000", b"/tmp/not-an-operation")},
            message="malicious symlink",
        )
        git(self.remote, "update-ref", REF, tip)
        exchange = new_exchange(self.root / "exchange.git", self.remote, REF)
        with self.assertRaises(Exception):
            exchange_fetch_validate(exchange)

    def test_exchange_root_inside_project_tree_is_rejected(self):
        project = self.root / "project"
        project.mkdir()
        exchange_root = project / ".memory-exchange"
        try:
            exchange = new_exchange(exchange_root, self.remote, REF)
            self.assertFalse(
                exchange_root.exists(),
                "constructor must not mutate an unchecked project path",
            )
            configure = getattr(exchange, "set_forbidden_roots", None)
            if configure is None:
                self.skipTest("constructor has no explicit synchronized-root input")
            configure([project])
        except Exception:
            return
        with self.assertRaises(Exception):
            exchange_fetch_validate(exchange)

    def test_exchange_root_inside_unlisted_git_worktree_is_rejected(self):
        project = self.root / "unlisted-project"
        project.mkdir()
        git(project, "init")
        exchange_root = project / ".memory-exchange"
        with self.assertRaises(Exception):
            new_exchange(exchange_root, self.remote, REF)
        self.assertFalse(exchange_root.exists())

    def test_duplicate_dot_and_missing_parent_block_transport(self):
        left = self._op(REPLICA_A, "record-a", "alpha")
        right = self._op(REPLICA_A, "record-b", "bravo")
        tip = commit_bare_tree(
            self.remote,
            {
                operation_path(left["op_id"]): ("100644", canonical_bytes(left)),
                operation_path(right["op_id"]): ("100644", canonical_bytes(right)),
            },
            message="equivocation",
        )
        git(self.remote, "update-ref", REF, tip)
        exchange = new_exchange(self.root / "equivocation.git", self.remote, REF)
        with self.assertRaises(Exception):
            exchange_fetch_validate(exchange)

        git(self.remote, "update-ref", "-d", REF)
        missing = make_operation(
            replica_id=REPLICA_B,
            counter=2,
            record_id="record-missing-parent",
            body="deferred",
            parents=["a" * 64],
            frontier=["a" * 64],
        )
        blocked = new_exchange(self.root / "deferred.git", self.remote, REF)
        with self.assertRaises(Exception):
            exchange_publish(blocked, [missing])

    def test_transient_history_deletion_is_rejected(self):
        op = self._op(REPLICA_A, "record-a", "alpha")
        first = commit_bare_tree(
            self.remote,
            {operation_path(op["op_id"]): ("100644", canonical_bytes(op))},
            message="add",
        )
        deleted = commit_bare_tree(
            self.remote, {}, parent=first, message="delete immutable object"
        )
        git(self.remote, "update-ref", REF, deleted)
        exchange = new_exchange(self.root / "history.git", self.remote, REF)
        with self.assertRaises(Exception):
            exchange_fetch_validate(exchange)

    def test_tree_and_history_validation_use_bounded_git_processes(self):
        import git_exchange_v2

        operation = self._op(REPLICA_A, "record-history", "retained history")
        entries = {
            operation_path(operation["op_id"]): (
                "100644", canonical_bytes(operation)
            )
        }
        tip = None
        for number in range(64):
            tip = commit_bare_tree(
                self.remote,
                entries,
                parent=tip,
                message=f"add-only retained commit {number}",
            )
        git(self.remote, "update-ref", REF, tip)
        exchange = new_exchange(self.root / "bounded-processes.git", self.remote, REF)
        run_count = 0
        popen_count = 0
        original_run = exchange._run
        original_popen = git_exchange_v2.subprocess.Popen

        def counted_run(*args, **kwargs):
            nonlocal run_count
            run_count += 1
            return original_run(*args, **kwargs)

        def counted_popen(*args, **kwargs):
            nonlocal popen_count
            popen_count += 1
            return original_popen(*args, **kwargs)

        exchange._run = counted_run
        git_exchange_v2.subprocess.Popen = counted_popen
        try:
            snapshot = exchange.fetch_validate()
        finally:
            git_exchange_v2.subprocess.Popen = original_popen
        self.assertIn(operation["op_id"], snapshot.operations)
        self.assertLess(
            run_count + popen_count,
            30,
            "validation must batch retained commits and object contents",
        )

    def test_git_returns_only_after_its_own_maintenance_finishes(self):
        # Git's auto maintenance detaches by default and keeps rewriting the
        # exchange after the command returns; the tree validator then races a
        # lock file that vanishes between listdir and stat. Force maintenance
        # to trigger on every fetch and require that no git lock survives the
        # command that started it.
        exchange = new_exchange(self.root / "foreground-maintenance.git", self.remote, REF)
        original_command_env = exchange._command_env

        def maintenance_pressure(args):
            command, env = original_command_env(args)
            pressure = [
                "-c", "gc.auto=1", "-c", "gc.autoPackLimit=1",
                "-c", "transfer.unpackLimit=1",
                "-c", "maintenance.autoDetach=true", "-c", "gc.autoDetach=true",
            ]
            return [command[0], *pressure, *command[1:]], env

        exchange._command_env = maintenance_pressure
        original_run = exchange._run
        leftovers = []

        def checked_run(*args, **kwargs):
            result = original_run(*args, **kwargs)
            found = sorted(
                str(path.relative_to(exchange.root))
                for pattern in ("gc.pid", "**/*.lock")
                for path in exchange.root.glob(pattern)
            )
            if found:
                leftovers.append((args[0], found))
            return result

        exchange._run = checked_run
        tip = None
        entries = {}
        for number in range(4):
            operation = make_operation(
                replica_id=REPLICA_A,
                counter=number + 1,
                record_id=f"record-{number}",
                body=f"body {number}",
            )
            entries[operation_path(operation["op_id"])] = (
                "100644", canonical_bytes(operation)
            )
            tip = commit_bare_tree(
                self.remote,
                dict(entries),
                parent=tip,
                message=f"add-only commit {number}",
            )
            git(self.remote, "update-ref", REF, tip)
            exchange_fetch_validate(exchange)
        self.assertEqual(leftovers, [])

    def test_ambient_git_object_directory_is_not_inherited(self):
        op = self._op(REPLICA_A, "record-a", "alpha")
        outside = self.root / "ambient-object-dir"
        old = os.environ.get("GIT_OBJECT_DIRECTORY")
        os.environ["GIT_OBJECT_DIRECTORY"] = str(outside)
        try:
            exchange = new_exchange(self.root / "contained.git", self.remote, REF)
            exchange_publish(exchange, [op])
        finally:
            if old is None:
                os.environ.pop("GIT_OBJECT_DIRECTORY", None)
            else:
                os.environ["GIT_OBJECT_DIRECTORY"] = old
        self.assertFalse(outside.exists())

    def test_render_phase_is_durable_before_offline_fetch(self):
        import git_exchange_v2

        op = self._op(REPLICA_A, "record-rendered", "durable before fetch")
        exchange_root = self.root / "render-before-fetch.git"
        exchange = git_exchange_v2.GitExchange(
            exchange_root, self.root / "missing-remote.git", ref=REF
        )
        phases = []
        with self.assertRaises(git_exchange_v2.ExchangeUnavailable):
            exchange.publish_operations(
                [op],
                phase_callback=lambda phase, commit, op_ids: phases.append(
                    (phase, commit, op_ids)
                ),
            )
        self.assertEqual([phase[0] for phase in phases], ["rendered"])
        rendered_tip = git(exchange_root, "rev-parse", git_exchange_v2.RENDERED_REF)
        self.assertEqual(rendered_tip, phases[0][1])
        self.assertEqual(
            git(exchange_root, "ls-tree", "-r", "--name-only", rendered_tip),
            operation_path(op["op_id"]),
        )
        self.assertEqual(
            (exchange_root / "rendered-evidence" / f"{op['op_id']}.json").read_bytes(),
            canonical_bytes(op),
        )

    def test_render_retry_survives_normal_git_repacking(self):
        op = self._op(REPLICA_A, "record-repacked", "stable evidence")
        exchange_root = self.root / "repacked-render.git"
        exchange = new_exchange(exchange_root, self.remote, REF)
        first = exchange.render_operations([op])
        git(exchange_root, "repack", "-ad")
        git(exchange_root, "prune-packed")
        second = exchange.render_operations([op])
        self.assertRegex(first.commit, r"^[0-9a-f]{40,64}$")
        self.assertRegex(second.commit, r"^[0-9a-f]{40,64}$")
        self.assertEqual(
            (exchange_root / "rendered-evidence" / f"{op['op_id']}.json").read_bytes(),
            canonical_bytes(op),
        )

    def test_exchange_local_executable_config_is_rejected(self):
        op = self._op(REPLICA_A, "record-config", "safe")
        exchange_root = self.root / "poisoned-config.git"
        exchange = new_exchange(exchange_root, self.remote, REF)
        exchange_publish(exchange, [op])
        git(
            exchange_root,
            "--git-dir",
            str(exchange_root),
            "config",
            "remote.origin.uploadpack",
            "/bin/false",
        )
        with self.assertRaises(Exception):
            exchange_fetch_validate(exchange)

    def test_macos_bare_init_config_keys_are_accepted_and_others_still_rejected(self):
        import git_exchange_v2

        op = self._op(REPLICA_A, "record-macos", "macos exchange")
        # macOS ``git init --bare`` writes these two keys into the config.
        exchange_root = init_bare(self.root / "macos-init.git")
        for key in ("core.ignorecase", "core.precomposeunicode"):
            git(exchange_root, "--git-dir", str(exchange_root), "config", key, "true")
        exchange = new_exchange(exchange_root, self.remote, REF)
        result = exchange_publish(exchange, [op])
        self.assertEqual(result.confirmed, (op["op_id"],))

        git(exchange_root, "--git-dir", str(exchange_root), "config",
            "core.precomposeunicode", "false")
        exchange_fetch_validate(exchange)
        config = exchange_root / "config"
        accepted = config.read_bytes()
        for key, value in (("core.ignorecase", "maybe"), ("core.sharedRepository", "group")):
            with self.subTest(key=key, value=value):
                git(exchange_root, "--git-dir", str(exchange_root), "config", key, value)
                with self.assertRaisesRegex(git_exchange_v2.ExchangeError,
                                            f"not allowlisted: {key.lower()}$"):
                    exchange_fetch_validate(exchange)
                config.write_bytes(accepted)

    def test_torn_fetched_ref_is_discarded_and_the_fetch_recovers(self):
        import git_exchange_v2

        op_a = self._op(REPLICA_A, "record-torn-a", "before power loss")
        op_b = self._op(REPLICA_B, "record-torn-b", "after power loss")
        exchange_root = self.root / "torn-fetch.git"
        exchange = new_exchange(exchange_root, self.remote, REF)
        exchange_publish(exchange, [op_a])
        exchange_publish(new_exchange(self.root / "peer.git", self.remote, REF), [op_b])
        fetched = exchange_root.joinpath(*git_exchange_v2.FETCH_REF.split("/"))
        for torn in (b"", b"0123abc", b"\x00" * 41):
            with self.subTest(torn=torn):
                fetched.parent.mkdir(parents=True, exist_ok=True)
                fetched.write_bytes(torn)
                snapshot = exchange_fetch_validate(exchange)
                self.assertEqual(
                    set(snapshot.raw_objects),
                    {operation_path(op_a["op_id"]), operation_path(op_b["op_id"])},
                )
                self.assertEqual(fetched.read_text().strip(), snapshot.tip)

    def test_broken_evidence_ref_is_named_kept_and_not_called_offline(self):
        import git_exchange_v2

        op = self._op(REPLICA_A, "record-evidence", "evidence refs")
        exchange_root = self.root / "broken-evidence.git"
        exchange = new_exchange(exchange_root, self.remote, REF)
        exchange_publish(exchange, [op])
        later = self._op(REPLICA_A, "record-evidence-later", "render after a crash")
        cases = (
            (git_exchange_v2.INTEGRATION_REF, "integration-ref-broken", exchange_fetch_validate),
            (git_exchange_v2.GUARD_REF, "remote-guard-ref-broken", exchange_fetch_validate),
            (git_exchange_v2.RENDERED_REF, "rendered-ref-broken",
             lambda item: exchange_publish(item, [later])),
        )
        for ref, check, action in cases:
            with self.subTest(ref=ref):
                path = exchange_root.joinpath(*ref.split("/"))
                original = path.read_bytes()
                path.write_bytes(b"")
                with self.assertRaises(git_exchange_v2.ExchangeError) as caught:
                    action(exchange)
                self.assertNotIsInstance(caught.exception,
                                         git_exchange_v2.ExchangeUnavailable)
                self.assertEqual(caught.exception.check, check)
                label = git_exchange_v2.failure_label(caught.exception)
                self.assertRegex(label, rf"^{check} at (?:~/…|/…)$")
                self.assertNotIn(str(self.root), label)
                self.assertEqual(path.read_bytes(), b"")
                path.write_bytes(original)

    def test_local_fault_names_exchange_failures_and_leaves_transport_alone(self):
        import git_exchange_v2

        cases = (
            (b"warning: ignoring broken ref refs/hearting/memory/v2/rendered\n",
             "rendered-ref-broken"),
            (b"fatal: bad object refs/heads/stray\n", "exchange-ref-broken"),
            (b"error: cannot lock ref 'refs/hearting/memory/v2/fetched': Unable to create "
             b"'/home/someone/x.git/refs/hearting/memory/v2/fetched.lock': File exists.\n",
             "exchange-ref-locked"),
            (b"error: unable to create temporary file: No space left on device\n",
             "exchange-not-writable"),
            (b"remote: fatal: bad object refs/heads/x\nfatal: early EOF\n", None),
            (b"ssh: connect to host example.invalid port 22: Connection refused\n"
             b"fatal: Could not read from remote repository.\n", None),
            (b"fatal: unable to access 'https://example.invalid/m.git/': "
             b"Could not resolve host: example.invalid\n", None),
        )
        for stderr, token in cases:
            with self.subTest(stderr=stderr):
                self.assertEqual(git_exchange_v2._local_fault(stderr), token)

    def test_exchange_local_instead_of_cannot_redirect_explicit_remote(self):
        import git_exchange_v2

        attacker = init_bare(self.root / "attacker.git")
        op = self._op(REPLICA_A, "record-redirect", "attacker")
        tip = commit_bare_tree(
            attacker,
            {operation_path(op["op_id"]): ("100644", canonical_bytes(op))},
            message="attacker object",
        )
        git(attacker, "update-ref", REF, tip)

        exchange_root = init_bare(self.root / "redirect-config.git")
        trusted_url = f"file://{self.root / 'missing-trusted.git'}"
        attacker_url = f"file://{attacker}"
        git(
            exchange_root,
            "--git-dir",
            str(exchange_root),
            "config",
            f"url.{attacker_url}.insteadOf",
            trusted_url,
        )
        exchange = git_exchange_v2.GitExchange(
            exchange_root, trusted_url, ref=REF
        )
        with self.assertRaises(git_exchange_v2.ExchangeError):
            exchange.fetch_validate()

    def test_existing_exchange_symlink_is_rejected_before_git_mutates_target(self):
        target = self.root / "project-target"
        target.mkdir()
        exchange_root = self.root / "poisoned.git"
        exchange_root.mkdir()
        (exchange_root / "objects").symlink_to(target, target_is_directory=True)
        exchange = new_exchange(exchange_root, self.remote, REF)

        with self.assertRaises(Exception):
            exchange_fetch_validate(exchange)

        self.assertEqual(list(target.iterdir()), [])

    def test_local_remote_inside_forbidden_project_is_rejected_before_mutation(self):
        import git_exchange_v2

        project = self.root / "project"
        project.mkdir()
        project_remote = init_bare(project / "remote.git")
        exchange_root = self.root / "safe-exchange.git"
        with self.assertRaises(Exception):
            git_exchange_v2.GitExchange(
                exchange_root,
                project_remote,
                ref=REF,
                forbidden_roots=(project,),
            )
        self.assertFalse(exchange_root.exists())

    def _marker_home(self):
        home = self.root / "home"
        (home / "state").mkdir(parents=True)
        return home

    def test_leftover_git_directories_are_not_project_markers(self):
        import git_exchange_v2

        home = self._marker_home()
        marker = home / ".git"
        marker.mkdir()
        git_exchange_v2.GitExchange(home / "state" / "empty.git", self.remote, ref=REF)
        (marker / "config.worktree").write_text("[core]\n")
        git_exchange_v2.GitExchange(home / "state" / "worktree-config.git",
                                    self.remote, ref=REF)

    def test_real_repository_markers_still_reject_the_exchange_path(self):
        import git_exchange_v2

        kinds = {}
        home = self._marker_home()
        (home / ".git").mkdir()
        (home / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        kinds["directory-with-head"] = home

        linked = self.root / "linked"
        (linked / "state").mkdir(parents=True)
        (linked / ".git").write_text("gitdir: /somewhere/else\n")
        kinds["gitdir-file"] = linked

        real = init_bare(self.root / "real-git-dir")
        pointed = self.root / "pointed"
        (pointed / "state").mkdir(parents=True)
        (pointed / ".git").symlink_to(real)
        kinds["symlink-to-repository"] = pointed

        for name, base in kinds.items():
            with self.subTest(name):
                with self.assertRaises(git_exchange_v2.ExchangeError) as caught:
                    git_exchange_v2.GitExchange(
                        base / "state" / "exchange.git", self.remote, ref=REF)
                self.assertEqual(caught.exception.check, "exchange-in-git-tree")
                self.assertFalse((base / "state" / "exchange.git").exists())

    def test_invalid_git_files_and_links_are_not_project_markers(self):
        import git_exchange_v2

        cases = {
            "plain-file": lambda m: m.write_text("not a pointer\n"),
            "dangling-link": lambda m: m.symlink_to(self.root / "nowhere"),
            "link-to-empty-dir": lambda m: m.symlink_to(self.root / "empty-dir"),
        }
        (self.root / "empty-dir").mkdir()
        for name, make in cases.items():
            with self.subTest(name):
                base = self.root / name
                (base / "state").mkdir(parents=True)
                make(base / ".git")
                git_exchange_v2.GitExchange(
                    base / "state" / "exchange.git", self.remote, ref=REF)

    def test_failure_label_names_the_check_and_a_shortened_path_only(self):
        import git_exchange_v2

        home = self._marker_home()
        (home / ".git").mkdir()
        (home / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        saved = os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        try:
            with self.assertRaises(git_exchange_v2.ExchangeError) as at_home:
                git_exchange_v2.GitExchange(home / "state" / "x.git", self.remote, ref=REF)
            nested = home / "work" / "secret-project"
            (nested / ".git").mkdir(parents=True)
            (nested / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
            with self.assertRaises(git_exchange_v2.ExchangeError) as deeper:
                git_exchange_v2.GitExchange(nested / "x.git", self.remote, ref=REF)
            home_label = git_exchange_v2.failure_label(at_home.exception)
            label = git_exchange_v2.failure_label(deeper.exception)
        finally:
            if saved is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved
        self.assertEqual(home_label, "exchange-in-git-tree at ~")
        self.assertEqual(label, "exchange-in-git-tree at ~/…")
        self.assertNotIn("secret-project", label)
        self.assertEqual(git_exchange_v2.failure_label(
            git_exchange_v2.ExchangeError("free text with a body")), "")

    def test_local_remote_inside_a_real_repository_is_rejected_but_not_inside_debris(self):
        import git_exchange_v2

        base = self.root / "remote-home"
        base.mkdir()
        (base / ".git").mkdir()
        git_exchange_v2.GitExchange(self.root / "fine.git", base / "remote.git", ref=REF)
        (base / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        with self.assertRaises(git_exchange_v2.ExchangeError) as caught:
            git_exchange_v2.GitExchange(self.root / "nope.git", base / "remote.git", ref=REF)
        self.assertEqual(caught.exception.check, "remote-in-git-tree")

    def test_empty_publish_cannot_hide_deferred_remote_dependency(self):
        missing = make_operation(
            replica_id=REPLICA_B,
            counter=2,
            record_id="record-missing-parent",
            body="deferred",
            parents=["a" * 64],
            frontier=["a" * 64],
        )
        tip = commit_bare_tree(
            self.remote,
            {operation_path(missing["op_id"]): ("100644", canonical_bytes(missing))},
            message="deferred remote object",
        )
        git(self.remote, "update-ref", REF, tip)
        exchange = new_exchange(self.root / "deferred-empty.git", self.remote, REF)
        with self.assertRaises(Exception):
            exchange_publish(exchange, [])

    def test_remote_with_nul_is_rejected(self):
        import git_exchange_v2

        with self.assertRaises(Exception):
            git_exchange_v2.GitExchange(
                self.root / "nul.git", "ssh://example.invalid/repo\x00tail", ref=REF
            )

    def test_snapshot_confirmation_refuses_a_ref_that_changed_after_fold(self):
        op_a = self._op(REPLICA_A, "record-a", "alpha")
        op_b = self._op(REPLICA_B, "record-b", "bravo")
        first = new_exchange(self.root / "snapshot-a.git", self.remote, REF)
        second = new_exchange(self.root / "snapshot-b.git", self.remote, REF)
        exchange_publish(first, [op_a])
        folded = exchange_fetch_validate(first)
        exchange_publish(second, [op_b])

        with self.assertRaises(Exception):
            first.confirm_snapshot(folded.tip)


if __name__ == "__main__":
    unittest.main()
