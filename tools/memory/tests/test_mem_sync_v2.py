#!/usr/bin/env python3
"""End-to-end, two-server checks through the public mem.py CLI."""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import datetime
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from helpers import (
    EdgeHistory, MEMORY_DIR, canonical_bytes, commit_bare_tree, git, init_bare, load_module,
    make_operation, operation_path, payload, record_post_state,
)


MEM = MEMORY_DIR / "mem.py"
REF = "refs/heads/memory-v2"


class MemTwoServerSyncTest(unittest.TestCase):

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.project = self.root / "project"
        self.project.mkdir()
        git(self.project, "init")
        git(self.project, "remote", "add", "origin", "https://example.invalid/team/project.git")
        (self.project / "README.md").write_text("project bytes must stay unchanged\n")
        self.remote = init_bare(self.root / "remote.git")
        self.stores = {name: self.root / f"store-{name}" for name in ("a", "b")}
        self.exchanges = {name: self.root / f"exchange-{name}.git" for name in ("a", "b")}
        self.projects_source = self.root / "runtime-projects"
        self.projects_source.mkdir()
        for name in self.stores:
            result = self._mem(name, "index", "--rebuild")
            self.assertEqual(result.returncode, 0, result.stderr)
            self._activate_fresh(name)

    def tearDown(self):
        self.tempdir.cleanup()

    def _environment(self, name: str, *, remote: bool = False) -> dict[str, str]:
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("MEM_")
        }
        # Never inherit the ambient HOME or XDG_CONFIG_HOME: the shared exchange
        # policy file lives there and may name a real remote. The remote is off
        # here unless this test asks for its own local bare repository below.
        home = self.root / "home"
        config = self.root / "config"
        (config / "hearting").mkdir(parents=True, exist_ok=True)
        home.mkdir(exist_ok=True)
        (config / "hearting" / "memory-sync.json").write_text(
            '{"enabled": false}\n', encoding="utf-8")
        gitconfig = self.root / "gitconfig"
        gitconfig.write_text(
            "[user]\n\tname = v2 tests\n\temail = v2-tests@example.invalid\n",
            encoding="utf-8")
        for key in ("MEM_SYNC_REMOTE", "MEM_SYNC_REMOTE_URL", "MEM_SYNC_DIR",
                    "MEM_SYNC_REF", "MEM_DUMP_PUSH"):
            env.pop(key, None)
        env.update({
            "AGENT_HOME": str(self.root / "agent-home"),
            "CODEX_SESSIONS": str(self.root / "codex-sessions"),
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "HOME": str(home),
            "MEM_DUMP_COMMIT": "0",
            "MEM_EXCHANGE_AUTO": "0",
            "MEM_PROJECTS": str(self.projects_source),
            "MEM_STORE": str(self.stores[name]),
            "XDG_CONFIG_HOME": str(config),
            "XDG_STATE_HOME": str(self.root / f"state-{name}"),
        })
        if remote:
            env.update({
                "MEM_SYNC_DIR": str(self.exchanges[name]),
                "MEM_SYNC_REF": REF,
                "MEM_SYNC_REMOTE": "1",
                "MEM_SYNC_REMOTE_URL": str(self.remote),
            })
        return env

    def _mem(self, name: str, *args: str, remote: bool = False):
        return subprocess.run(
            [sys.executable, str(MEM), *args],
            cwd=self.project,
            env=self._environment(name, remote=remote),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )

    def _activate_fresh(self, name: str) -> None:
        sync = load_module("sync_v2")
        connection = sqlite3.connect(self.stores[name] / "memory.db")
        try:
            connection.execute("BEGIN IMMEDIATE")
            sync.initialize_fresh_v2_epoch(
                connection, "test-fresh-epoch", proof="empty-store-proof"
            )
            sync.activate_v2_only_fence(
                connection,
                "test-fresh-epoch",
                fence_proof="test-suite-v2-only-writer-proof",
                operator_authorized=True,
            )
            connection.commit()
        finally:
            connection.close()

    def _sync(self, name: str) -> dict:
        result = self._mem(name, "sync", "--json", remote=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def _rows(self, name: str) -> list[tuple[str, str]]:
        connection = sqlite3.connect(self.stores[name] / "memory.db")
        try:
            return connection.execute(
                "SELECT id,body FROM records ORDER BY id"
            ).fetchall()
        finally:
            connection.close()

    def _record_states(self, name: str) -> list[tuple]:
        connection = sqlite3.connect(self.stores[name] / "memory.db")
        try:
            return connection.execute(
                "SELECT id,body,status,canonical_id,superseded_by,strength "
                "FROM records ORDER BY id"
            ).fetchall()
        finally:
            connection.close()

    @staticmethod
    def _written_id(result: subprocess.CompletedProcess) -> str:
        for line in reversed(result.stdout.splitlines()):
            if re.match(r"^\[(write|upsert|reinforce)\]", line):
                return line.rsplit(maxsplit=1)[-1]
        raise AssertionError(f"write output contained no record id: {result.stdout!r}")

    def _digests(self, name: str) -> tuple[str, str]:
        connection = sqlite3.connect(self.stores[name] / "memory.db")
        try:
            return connection.execute(
                "SELECT object_set_digest,materialized_digest "
                "FROM sync_peer_state WHERE peer_id='origin'"
            ).fetchone()
        finally:
            connection.close()

    def test_offline_writes_converge_without_project_tree_mutation(self):
        project_before = {
            path.relative_to(self.project): path.read_bytes()
            for path in self.project.rglob("*")
            if path.is_file() and ".git" not in path.parts
        }

        add_a = self._mem(
            "a", "add", "durable", "lesson",
            "server A durable memory survives an offline interval",
            "--entity", '"quoted-entity"', "--entity", "alpha-entity",
        )
        self.assertEqual(add_a.returncode, 0, add_a.stderr)
        first = self._sync("a")
        self.assertEqual(first["status"], "remote-confirmed")
        passive = self._sync("b")
        self.assertEqual(passive["status"], "remote-confirmed")
        self.assertEqual(passive["phases"]["remote-render"], "not-applicable")
        self.assertEqual(passive["phases"]["remote-commit"], "not-applicable")
        self.assertEqual(passive["phases"]["remote-push"], "not-applicable")
        self.assertEqual(passive["phases"]["remote-confirm"], "ok")
        self.assertEqual(self._rows("a"), self._rows("b"))

        # Both replicas author while disconnected. Sequential reconnects must
        # preserve the immutable union, then a final fetch must converge bytes.
        add_a2 = self._mem(
            "a", "add", "durable", "decision",
            "server A authors a second disconnected causal operation",
        )
        add_b2 = self._mem(
            "b", "add", "durable", "decision",
            "server B authors its own disconnected causal operation",
        )
        self.assertEqual(add_a2.returncode, 0, add_a2.stderr)
        self.assertEqual(add_b2.returncode, 0, add_b2.stderr)
        self._sync("a")
        self._sync("b")
        self._sync("a")

        self.assertEqual(self._rows("a"), self._rows("b"))
        self.assertEqual(len(self._rows("a")), 3)
        self.assertEqual(self._digests("a"), self._digests("b"))
        self.assertEqual(
            (self.stores["a"] / "dump.jsonl").read_bytes(),
            (self.stores["b"] / "dump.jsonl").read_bytes(),
        )
        tree_paths = git(self.remote, "ls-tree", "-r", "--name-only", REF).splitlines()
        self.assertTrue(tree_paths)
        self.assertTrue(all(path.startswith("protocol/v2/ops/") for path in tree_paths))

        project_after = {
            path.relative_to(self.project): path.read_bytes()
            for path in self.project.rglob("*")
            if path.is_file() and ".git" not in path.parts
        }
        self.assertEqual(project_after, project_before)

    def test_cli_renders_outbox_before_an_offline_fetch(self):
        added = self._mem(
            "a", "add", "durable", "lesson", "render before offline transport"
        )
        self.assertEqual(added.returncode, 0, added.stderr + added.stdout)
        original_remote = self.remote
        self.remote = self.root / "missing-offline-remote.git"
        try:
            result = self._mem("a", "sync", "--json", remote=True)
        finally:
            self.remote = original_remote
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["reason"], "remote-unavailable")
        self.assertEqual(payload["phases"]["remote-render"], "ok")
        self.assertEqual(payload["phases"]["remote-fetch-validate"], "failed")
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            states = connection.execute(
                "SELECT state,rendered_path FROM sync_outbox"
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(len(states), 1)
        self.assertEqual(states[0][0], "rendered")
        self.assertRegex(states[0][1], r"^protocol/v2/ops/[0-9a-f]{2}/[0-9a-f]{64}\.json$")

    def _outbox_states(self, name: str) -> list[str]:
        connection = sqlite3.connect(self.stores[name] / "memory.db")
        try:
            return [row[0] for row in connection.execute("SELECT state FROM sync_outbox")]
        finally:
            connection.close()

    def test_macos_exchange_config_keys_sync_to_remote_confirmed(self):
        # macOS ``git init --bare`` writes ignorecase and precomposeunicode.
        exchange = init_bare(self.exchanges["a"])
        for key in ("core.ignorecase", "core.precomposeunicode"):
            git(exchange, "--git-dir", str(exchange), "config", key, "true")
        added = self._mem("a", "add", "durable", "lesson", "a mac exchange still syncs")
        self.assertEqual(added.returncode, 0, added.stderr + added.stdout)
        self.assertEqual(self._sync("a")["status"], "remote-confirmed")
        self.assertEqual(self._outbox_states("a"), ["confirmed"])

        git(exchange, "--git-dir", str(exchange), "config", "core.sharedRepository", "group")
        refused = self._mem("a", "sync", "--json", remote=True)
        self.assertEqual(refused.returncode, 2, refused.stderr + refused.stdout)
        self.assertEqual(json.loads(refused.stdout)["reason"], "exchange-validation-failed")

    def test_empty_fetched_ref_heals_and_sync_reaches_remote_confirmed(self):
        first = self._mem("a", "add", "durable", "lesson", "sent before the power loss")
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        self._sync("a")
        fetched = self.exchanges["a"] / "refs" / "hearting" / "memory" / "v2" / "fetched"
        self.assertTrue(fetched.is_file())
        fetched.write_bytes(b"")
        second = self._mem("a", "add", "durable", "lesson", "queued after the power loss")
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)

        payload = self._sync("a")
        self.assertEqual(payload["status"], "remote-confirmed")
        self.assertEqual(self._outbox_states("a"), ["confirmed", "confirmed"])
        self.assertRegex(fetched.read_text(), r"^[0-9a-f]{40,64}\n$")

    def test_broken_integration_ref_names_its_cause_instead_of_offline(self):
        added = self._mem("a", "add", "durable", "lesson", "integration evidence")
        self.assertEqual(added.returncode, 0, added.stderr + added.stdout)
        self._sync("a")
        integration = (self.exchanges["a"] / "refs" / "hearting" / "memory" / "v2"
                       / "integration")
        integration.write_bytes(b"")

        result = self._mem("a", "sync", "--json", remote=True)
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "hard-failure")
        self.assertEqual(payload["reason"],
                         "exchange-validation-failed:integration-ref-broken at /…")
        self.assertNotIn(str(self.root), result.stdout)
        self.assertEqual(integration.read_bytes(), b"")

    def test_sync_json_redacts_host_paths_from_exchange_errors(self):
        env = self._environment("a", remote=True)
        unsafe = self.project / "unsafe-exchange"
        env["MEM_SYNC_DIR"] = str(unsafe)
        result = subprocess.run(
            [sys.executable, str(MEM), "sync", "--json"],
            cwd=self.project,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(
            payload["reason"],
            "exchange-validation-failed:exchange-in-git-tree at /…")
        self.assertNotIn(str(self.project), result.stdout)
        self.assertFalse(unsafe.exists())

    def test_exchange_is_rejected_inside_another_registered_non_git_project(self):
        other_project = self.root / "plain-project-b"
        other_project.mkdir()
        encoded = re.sub(r"[/._]", "-", str(other_project))
        (self.projects_source / encoded).mkdir()
        unsafe = other_project / "exchange.git"
        env = self._environment("a", remote=True)
        env["MEM_SYNC_DIR"] = str(unsafe)
        result = subprocess.run(
            [sys.executable, str(MEM), "sync", "--json"],
            cwd=self.project,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        self.assertEqual(
            json.loads(result.stdout)["reason"],
            "exchange-validation-failed:exchange-in-forbidden-root",
        )
        self.assertFalse(unsafe.exists())

    def test_explicit_descendant_decision_clears_blocked_status(self):
        added = self._mem(
            "a", "add", "durable", "lesson", "base for blocked resolution"
        )
        self.assertEqual(added.returncode, 0, added.stderr + added.stdout)
        record_id = self._written_id(added)
        self._sync("a")
        self._sync("b")

        reinforced = self._mem("a", "reinforce", record_id)
        deleted = self._mem("b", "delete", record_id)
        self.assertEqual(reinforced.returncode, 0, reinforced.stderr + reinforced.stdout)
        self.assertEqual(deleted.returncode, 0, deleted.stderr + deleted.stdout)
        self._sync("a")
        blocked_sync = self._mem("b", "sync", "--json", remote=True)
        self.assertEqual(blocked_sync.returncode, 1, blocked_sync.stderr + blocked_sync.stdout)
        self.assertEqual(json.loads(blocked_sync.stdout)["reason"], "blocked-operations")

        decision = self._mem("b", "reinforce", record_id)
        self.assertEqual(decision.returncode, 0, decision.stderr + decision.stdout)
        self._sync("b")
        self._sync("a")
        connection = sqlite3.connect(self.stores["b"] / "memory.db")
        try:
            resolved = connection.execute(
                "SELECT COUNT(*) FROM sync_applied "
                "WHERE result LIKE 'blocked-resolved:%'"
            ).fetchone()[0]
            unresolved = connection.execute(
                "SELECT COUNT(*) FROM sync_applied WHERE result LIKE 'blocked:%'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertGreaterEqual(resolved, 1)
        self.assertEqual(unresolved, 0)

    def test_per_record_decisions_clear_a_blocked_multi_record_operation(self):
        first = self._mem("a", "add", "durable", "lesson", "first lesson body")
        second = self._mem("a", "add", "durable", "lesson", "second lesson body")
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        first_id, second_id = self._written_id(first), self._written_id(second)
        self._sync("a")
        self._sync("b")

        # a edits the first record while b supersedes it by the second one:
        # b's operation touches two records and is blocked.
        reinforced = self._mem("a", "reinforce", first_id)
        superseded = self._mem("b", "supersede", first_id, "--by", second_id)
        self.assertEqual(reinforced.returncode, 0, reinforced.stderr + reinforced.stdout)
        self.assertEqual(superseded.returncode, 0, superseded.stderr + superseded.stdout)
        self._sync("a")
        blocked_sync = self._mem("b", "sync", "--json", remote=True)
        self.assertEqual(json.loads(blocked_sync.stdout)["reason"], "blocked-operations")

        # An explicit later decision on each record, one record at a time.
        for record_id in (first_id, second_id):
            decision = self._mem("b", "reinforce", record_id)
            self.assertEqual(decision.returncode, 0, decision.stderr + decision.stdout)
        final = self._mem("b", "sync", "--json", remote=True)
        self.assertEqual(final.returncode, 0, final.stderr + final.stdout)
        connection = sqlite3.connect(self.stores["b"] / "memory.db")
        try:
            unresolved = connection.execute(
                "SELECT COUNT(*) FROM sync_applied WHERE result LIKE 'blocked:%'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(unresolved, 0)

    def test_blocked_multi_record_resolution_takes_one_decision_per_record(self):
        mem = load_module("mem")

        def operation(parents, *records):
            return SimpleNamespace(
                parents=tuple(parents),
                payload={"mutations": [{"record_id": record} for record in records]},
            )

        operations = {
            "base": operation((), "record-r", "record-s"),
            "edit": operation(("base",), "record-r"),
            "supersede": operation(("base",), "record-r", "record-s"),
            "decide-r": operation(("edit", "supersede"), "record-r"),
            "decide-s": operation(("supersede",), "record-s"),
            "unaware-s": operation(("base",), "record-s"),
        }
        classification = SimpleNamespace(operations=operations)
        decided = SimpleNamespace(
            classification=classification,
            accepted=tuple(operations),
            blocked={"supersede": object()},
            frontiers={"record-r": ("decide-r",), "record-s": ("decide-s",)},
        )
        self.assertEqual(mem._resolved_blocked_map(decided), {"supersede": "decide-r"})
        # A record whose head never observed the blocked operation keeps it blocked.
        unaware = SimpleNamespace(
            classification=classification,
            accepted=tuple(operations),
            blocked={"supersede": object()},
            frontiers={"record-r": ("decide-r",), "record-s": ("unaware-s",)},
        )
        self.assertEqual(mem._resolved_blocked_map(unaware), {})

    def test_removing_the_source_settles_a_blocked_supersession(self):
        record_ids = []
        for word in ("replaced", "replacing"):
            added = self._mem("a", "add", "durable", "lesson", f"{word} durable lesson body")
            self.assertEqual(added.returncode, 0, added.stderr)
            record_ids.append(self._written_id(added))
        replaced, replacing = record_ids
        self._sync("a")
        self._sync("b")
        self.assertEqual(self._mem("a", "reinforce", replaced).returncode, 0)
        self.assertEqual(self._mem("b", "supersede", replaced, "--by", replacing).returncode, 0)
        self._sync("a")
        # The source is still active against the block's intent: that stays visible.
        blocked = self._mem("b", "sync", "--json", remote=True)
        self.assertEqual(blocked.returncode, 1, blocked.stderr + blocked.stdout)
        self.assertEqual(json.loads(blocked.stdout)["reason"], "blocked-operations")
        kept = [row for row in self._record_states("b") if row[0] == replacing]

        self.assertEqual(self._mem("b", "delete", replaced).returncode, 0)
        # The replacing record was never touched again, and nothing is left to do.
        for name in "ba":
            self.assertEqual(self._sync(name)["status"], "remote-confirmed")
            self.assertEqual(self._record_states(name), kept)
        self.assertEqual(self._digests("a"), self._digests("b"))

    def test_blocked_supersession_needs_a_decision_only_on_its_source(self):
        protocol = load_module("protocol_v2")

        def operation(parents, kind, *mutations):
            return SimpleNamespace(parents=tuple(parents), payload={
                "kind": kind,
                "mutations": [{"record_id": record, **({"edge": {}} if edge else {})}
                              for record, edge in mutations]})

        operations = {
            "base": operation((), "put", ("r", False), ("s", False), ("kept", False)),
            "by-1": operation(("base",), "supersede", ("r", True), ("kept", False)),
            "by-2": operation(("base", "by-1"), "supersede", ("s", True), ("kept", False)),
            "merge": operation(("base",), "merge", ("r", True), ("kept", False)),
            "expire": operation(("by-1", "by-2", "merge"), "tombstone", ("r", False), ("s", False)),
            "edit-kept": operation(("by-2",), "put", ("kept", False)),
        }

        def resolve(blocked, **frontiers):
            return protocol.resolved_blocked_by(SimpleNamespace(
                classification=SimpleNamespace(operations=operations),
                accepted=tuple(operations), blocked=dict.fromkeys(blocked, object()),
                frontiers={record: (head,) for record, head in frontiers.items()}))

        chain = ("by-1", "by-2")
        self.assertEqual(resolve(chain, r="expire", s="expire", kept="by-2"),
                         {"by-1": "expire", "by-2": "expire"})
        # An undecided source stays blocked, whatever happened to its target.
        self.assertEqual(resolve(chain, r="by-1", s="by-2", kept="edit-kept"), {})
        # A merge also rewrites the record it keeps, so that one still counts.
        self.assertEqual(resolve(("merge",), r="expire", kept="merge"), {})

    def test_blocked_resolution_requires_every_final_maximal_head(self):
        mem = load_module("mem")

        def operation(parents):
            return SimpleNamespace(
                parents=tuple(parents),
                payload={"mutations": [{"record_id": "record-r"}]},
            )

        operations = {
            "base": operation(()),
            "update": operation(("base",)),
            "delete": operation(("base",)),
            "partial": operation(("delete",)),
            "decision": operation(("update", "delete")),
        }
        classification = SimpleNamespace(operations=operations)
        unsafe = SimpleNamespace(
            classification=classification,
            accepted=tuple(operations),
            blocked={"delete": object()},
            frontiers={"record-r": ("update", "partial")},
        )
        self.assertEqual(mem._resolved_blocked_map(unsafe), {})
        safe = SimpleNamespace(
            classification=classification,
            accepted=tuple(operations),
            blocked={"delete": object()},
            frontiers={"record-r": ("decision",)},
        )
        self.assertEqual(mem._resolved_blocked_map(safe), {"delete": "decision"})

    def test_local_integration_fold_does_not_overstate_remote_peer_tip(self):
        mem = load_module("mem")
        protocol = load_module("protocol_v2")
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            fetched_tip = "a" * 40
            local_integration_tip = "b" * 40
            folded = protocol.fold_operations([])
            connection.execute("BEGIN IMMEDIATE")
            mem._apply_fold(connection, folded, fetched_tip, REF)
            connection.commit()
            connection.execute("BEGIN IMMEDIATE")
            mem._apply_fold(
                connection,
                folded,
                local_integration_tip,
                REF,
                record_peer=False,
            )
            connection.commit()
            peer = connection.execute(
                "SELECT fetched_tip,folded_tip FROM sync_peer_state "
                "WHERE peer_id='origin'"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(peer, (fetched_tip, fetched_tip))

    def test_copied_database_blocks_writes_until_explicit_replica_rotation(self):
        added = self._mem(
            "a", "add", "durable", "lesson",
            "the original server authors state before a database copy",
        )
        self.assertEqual(added.returncode, 0, added.stderr)
        clone_store = self.root / "store-clone"
        clone_store.mkdir()
        source = sqlite3.connect(self.stores["a"] / "memory.db")
        target = sqlite3.connect(clone_store / "memory.db")
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        self.stores["clone"] = clone_store

        blocked = self._mem(
            "clone", "add", "durable", "lesson",
            "a copied server must not reuse the predecessor replica dot",
        )
        self.assertEqual(blocked.returncode, 2, blocked.stderr + blocked.stdout)
        self.assertIn("copied replica state detected", blocked.stderr)
        status = self._mem("clone", "replica", "status", "--json")
        self.assertEqual(status.returncode, 2, status.stderr + status.stdout)
        self.assertTrue(json.loads(status.stdout)["rotation_required"])

        rotated = self._mem(
            "clone", "replica", "rotate", "--reason",
            "database copied to a distinct test server",
        )
        self.assertEqual(rotated.returncode, 0, rotated.stderr + rotated.stdout)
        accepted = self._mem(
            "clone", "add", "durable", "lesson",
            "the rotated server now owns a distinct replica identity",
        )
        self.assertEqual(accepted.returncode, 0, accepted.stderr + accepted.stdout)
        connection = sqlite3.connect(clone_store / "memory.db")
        try:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM sync_replica WHERE active=1"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM sync_replica WHERE active=0"
                ).fetchone()[0],
                1,
            )
        finally:
            connection.close()

    def test_copied_database_cannot_bypass_rotation_through_import(self):
        status = self._mem("a", "replica", "status", "--json")
        self.assertEqual(status.returncode, 0, status.stderr + status.stdout)
        clone_store = self.root / "store-import-clone"
        clone_store.mkdir()
        source = sqlite3.connect(self.stores["a"] / "memory.db")
        target = sqlite3.connect(clone_store / "memory.db")
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        self.stores["import-clone"] = clone_store
        donor = self.root / "donor.jsonl"
        donor.write_text(
            json.dumps({"id": "donor-record", "body": "must not import"}) + "\n",
            encoding="utf-8",
        )
        imported = self._mem("import-clone", "import", str(donor))
        self.assertEqual(imported.returncode, 2, imported.stderr + imported.stdout)
        self.assertIn("copied replica state detected", imported.stderr)
        self.assertEqual(self._rows("import-clone"), [])

    def test_local_phase_failure_is_typed_not_exit_zero(self):
        (self.stores["a"] / "dump.jsonl").mkdir()
        result = self._mem("a", "sync", "--json")
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        status = json.loads(result.stdout)
        self.assertEqual(status["status"], "hard-failure")
        self.assertEqual(status["reason"], "local-phase-failed")
        self.assertEqual(status["phases"]["compatibility-export"], "failed")
        self.assertTrue(all(
            outcome == "not-reached"
            for phase, outcome in status["phases"].items()
            if phase.startswith("remote-")
        ))

    def test_bulk_lifecycle_chunks_protocol_operations_atomically(self):
        added = self._mem(
            "a", "add", "working", "lesson",
            "expired bulk lifecycle operation chunking fixture",
        )
        self.assertEqual(added.returncode, 0, added.stderr + added.stdout)
        source_id = self._written_id(added)
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            columns = [
                row[1] for row in connection.execute("PRAGMA table_info(records)")
            ]
            template = list(connection.execute(
                f"SELECT {','.join(columns)} FROM records WHERE id=?", (source_id,)
            ).fetchone())
            index = {name: position for position, name in enumerate(columns)}
            rows = []
            for number in range(129):
                row = list(template)
                record_id = f"bulk-expired-{number:03d}"
                row[index["id"]] = record_id
                row[index["canonical_id"]] = record_id
                row[index["body"]] = f"expired bulk fixture {number:03d}"
                row[index["source"]] = f"bulk-lifecycle:{number:03d}"
                row[index["expires"]] = "2000-01-01"
                rows.append(row)
            connection.execute("DELETE FROM records")
            connection.executemany(
                f"INSERT INTO records VALUES({','.join('?' for _ in columns)})", rows
            )
            connection.commit()
        finally:
            connection.close()

        result = self._mem("a", "lifecycle", "--apply")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            remaining = connection.execute("SELECT COUNT(*) FROM records").fetchone()[0]
            payloads = [
                json.loads(bytes(row[0]))
                for row in connection.execute(
                    "SELECT payload_bytes FROM sync_objects ORDER BY op_id"
                )
            ]
        finally:
            connection.close()
        tombstone_sizes = sorted(
            len(payload["mutations"])
            for payload in payloads if payload["kind"] == "tombstone"
        )
        self.assertEqual(remaining, 0)
        self.assertEqual(tombstone_sizes, [1, 128])

    def test_lifecycle_rollback_leaves_no_phantom_compat_graveyard(self):
        added = self._mem(
            "a", "add", "working", "lesson",
            "rollback must not publish phantom graveyard evidence",
        )
        self.assertEqual(added.returncode, 0, added.stderr + added.stdout)
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            connection.execute("UPDATE records SET expires='2000-01-01'")
            connection.commit()
        finally:
            connection.close()
        script = f"""
import sys
sys.path.insert(0, {str(MEMORY_DIR)!r})
import mem
def fail_capture(*args, **kwargs):
    raise RuntimeError('injected capture rollback')
mem._capture_tombstone_groups = fail_capture
try:
    mem.lifecycle(apply=True)
except RuntimeError:
    pass
else:
    raise SystemExit('expected injected rollback')
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=self.project,
            env=self._environment("a"),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            remaining = connection.execute("SELECT COUNT(*) FROM records").fetchone()[0]
            tombstones = connection.execute(
                "SELECT COUNT(*) FROM sync_transactional_graveyard"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual((remaining, tombstones), (1, 0))
        self.assertFalse((self.stores["a"] / "deleted-records.jsonl").exists())

    def test_fold_computation_does_not_hold_the_sqlite_writer_lock(self):
        script = f"""
import sys, threading, time
from types import SimpleNamespace
sys.path.insert(0, {str(MEMORY_DIR)!r})
import mem
original = mem.protocol_v2.fold_operations
started = threading.Event()
calls = [0]
def slow_fold(operations):
    calls[0] += 1
    started.set()
    time.sleep(1.25)
    return original(operations)
mem.protocol_v2.fold_operations = slow_fold
failure = []
def run_fold():
    try:
        mem._ingest_and_fold_snapshot(
            SimpleNamespace(operations={{}}, tip=None),
            'refs/heads/memory-v2',
        )
    except BaseException as exc:
        failure.append(repr(exc))
thread = threading.Thread(target=run_fold)
thread.start()
assert started.wait(5)
begin = time.monotonic()
record_id = mem.write_record(
    'durable', 'project', 'lesson',
    'concurrent writer remains available during remote full fold',
    quiet=True,
)
elapsed = time.monotonic() - begin
thread.join(10)
assert not thread.is_alive(), 'fold thread did not finish'
assert not failure, failure
assert record_id, 'writer failed'
assert elapsed < 1.0, elapsed
assert calls[0] >= 2, calls
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=self.project,
            env=self._environment("a"),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_log_json_is_versioned_bounded_and_body_path_free(self):
        added = self._mem(
            "a", "add", "durable", "lesson",
            "secret-shaped body must not enter status telemetry",
        )
        self.assertEqual(added.returncode, 0, added.stderr + added.stdout)
        result = self._mem("a", "log", "--json", "--limit", "500")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status_schema"], 1)
        self.assertEqual(payload["status"], "local-only")
        self.assertEqual(payload["exit_code"], 0)
        self.assertLess(len(result.stdout.encode("utf-8")), 64 * 1024)
        self.assertTrue(payload["events"])
        for event in payload["events"]:
            self.assertNotIn("snippet", event)
            self.assertNotIn("cwd", event)
        self.assertNotIn("secret-shaped body", result.stdout)
        self.assertNotIn(str(self.project), result.stdout)

    def test_disabled_remote_does_not_hide_quarantine_in_sync_or_log(self):
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            connection.execute(
                "INSERT INTO sync_quarantine(op_id,classification,diagnostic_id,"
                "detail_code,payload_bytes) VALUES(?,?,?,?,?)",
                ("f" * 64, "quarantined-unsupported", "diag-future",
                 "unknown-minor", b"{}"),
            )
            connection.commit()
        finally:
            connection.close()
        synced = self._mem("a", "sync", "--json")
        self.assertEqual(synced.returncode, 1, synced.stderr + synced.stdout)
        sync_payload = json.loads(synced.stdout)
        self.assertEqual(sync_payload["status"], "quarantined")
        self.assertEqual(sync_payload["exit_code"], 1)

        logged = self._mem("a", "log", "--json")
        self.assertEqual(logged.returncode, 1, logged.stderr + logged.stdout)
        log_payload = json.loads(logged.stdout)
        self.assertEqual(log_payload["status"], "quarantined")
        self.assertEqual(log_payload["exit_code"], 1)
        self.assertEqual(log_payload["sync"]["status"], "quarantined")

    def test_remote_fold_preserves_server_local_last_accessed(self):
        added = self._mem(
            "a", "add", "durable", "lesson", "local access timestamp fixture"
        )
        self.assertEqual(added.returncode, 0, added.stderr + added.stdout)
        record_id = self._written_id(added)
        self._sync("a")
        self._sync("b")
        connection = sqlite3.connect(self.stores["b"] / "memory.db")
        try:
            connection.execute(
                "UPDATE records SET last_accessed='2099-01-01' WHERE id=?",
                (record_id,),
            )
            connection.commit()
        finally:
            connection.close()
        self._sync("b")
        connection = sqlite3.connect(self.stores["b"] / "memory.db")
        try:
            last_accessed = connection.execute(
                "SELECT last_accessed FROM records WHERE id=?", (record_id,)
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(last_accessed, "2099-01-01")

    def test_expiry_after_two_peers_expired_the_same_records_keeps_exchange_open(self):
        self.stores["c"] = self.root / "store-c"
        self.exchanges["c"] = self.root / "exchange-c.git"
        self.assertEqual(self._mem("c", "index", "--rebuild").returncode, 0)
        self._activate_fresh("c")
        record_ids = []
        for word in ("alpha", "beta"):
            added = self._mem("a", "add", "working", "lesson", f"{word} working record expires soon")
            self.assertEqual(added.returncode, 0, added.stderr)
            record_ids.append(self._written_id(added))
        for name in "abc":
            self.assertEqual(self._sync(name)["status"], "remote-confirmed")
        # Reading one record moves only this server's own access date.
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            connection.execute(
                "UPDATE records SET last_accessed='2098-12-31' WHERE id=?", (record_ids[0],))
            connection.commit()
        finally:
            connection.close()

        def expire(name):
            result = subprocess.run(
                [sys.executable, "-c",
                 f"import sys; sys.path.insert(0, {str(MEMORY_DIR)!r}); import mem\n"
                 "mem.today = lambda: '2099-01-01'\n"
                 "mem.lifecycle(apply=True, dup_scan=False)\n"],
                cwd=self.project, env=self._environment(name, remote=True),
                text=True, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)

        expire("b")
        expire("c")
        # The peers' concurrent expiries block each other, so the server still
        # holds both records under two tombstone heads and expires them itself.
        self.assertEqual(self._sync("b")["status"], "remote-confirmed")
        for name in "ca":
            received = json.loads(self._mem(name, "sync", "--json", remote=True).stdout)
            self.assertEqual(received["reason"], "blocked-operations")
        self.assertEqual([row[0] for row in self._rows("a")], sorted(record_ids))
        expire("a")
        self.assertEqual(self._rows("a"), [])
        for name in "abc":
            self.assertEqual(self._sync(name)["status"], "remote-confirmed")
            self.assertEqual(self._rows(name), [])

    def test_supersede_after_two_peers_deleted_the_record_keeps_exchange_open(self):
        self.stores["c"] = self.root / "store-c"
        self.exchanges["c"] = self.root / "exchange-c.git"
        self.assertEqual(self._mem("c", "index", "--rebuild").returncode, 0)
        self._activate_fresh("c")
        record_ids = []
        for word in ("alpha", "beta"):
            added = self._mem("a", "add", "durable", "lesson", f"{word} durable lesson kept for a while")
            self.assertEqual(added.returncode, 0, added.stderr)
            record_ids.append(self._written_id(added))
        for name in "abc":
            self.assertEqual(self._sync(name)["status"], "remote-confirmed")
        # Reading the records moves only this server's own access dates.
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            connection.execute("UPDATE records SET last_accessed='2098-12-31'")
            connection.commit()
        finally:
            connection.close()
        for name in "bc":
            for record_id in record_ids:
                self.assertEqual(self._mem(name, "delete", record_id).returncode, 0)
        self.assertEqual(self._sync("b")["status"], "remote-confirmed")
        for name in "ca":
            received = json.loads(self._mem(name, "sync", "--json", remote=True).stdout)
            self.assertEqual(received["reason"], "blocked-operations")

        replaced = self._mem("a", "supersede", record_ids[0], "--by", record_ids[1])
        self.assertEqual(replaced.returncode, 0, replaced.stderr + replaced.stdout)
        for name in "abc":
            self.assertEqual(self._sync(name)["status"], "remote-confirmed")
            self.assertEqual(
                {row[0]: (row[2], row[4]) for row in self._record_states(name)},
                {record_ids[0]: ("superseded", record_ids[1]), record_ids[1]: ("active", None)})

    def _after_expiry(self, name, call):
        """Run one ``mem`` call on a day when every working record has expired."""
        result = subprocess.run(
            [sys.executable, "-c",
             f"import json, sys; sys.path.insert(0, {str(MEMORY_DIR)!r}); import mem\n"
             f"mem.today = lambda: '2099-01-01'\nprint(json.dumps({call}))\n"],
            cwd=self.project, env=self._environment(name, remote=True),
            text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.splitlines()[-1])

    def _blocked_results(self, name):
        connection = sqlite3.connect(self.stores[name] / "memory.db")
        try:
            return [row[0].split(":")[0] for row in connection.execute(
                "SELECT result FROM sync_applied WHERE result LIKE 'blocked%'")]
        finally:
            connection.close()

    def _shared_working_records(self, *words):
        record_ids = []
        for word in words:
            added = self._mem("a", "add", "working", "lesson", f"{word} working record of both servers")
            self.assertEqual(added.returncode, 0, added.stderr)
            record_ids.append(self._written_id(added))
        for name in "ab":
            self.assertEqual(self._sync(name)["status"], "remote-confirmed")
        # Only this server read them, so the access dates differ between the two.
        connection = sqlite3.connect(self.stores["b"] / "memory.db")
        try:
            connection.execute("UPDATE records SET last_accessed='2098-12-31'")
            connection.commit()
        finally:
            connection.close()
        return record_ids

    EXPIRING = "mem._exchange_run_once(True)"

    def _check_expiry_follows_the_peers(self, call, done):
        first, second, graduated = self._shared_working_records("first", "second", "graduated")
        # Due only on the server that has not heard of the graduation.
        self.assertEqual(self._mem("a", "graduate", graduated).returncode, 0)
        for name in "aba":
            self.assertEqual(self._after_expiry(name, call), done)
            self.assertEqual([row[0] for row in self._rows(name)], [graduated])
            self.assertEqual(self._blocked_results(name), [])
        self.assertEqual(self._digests("a"), self._digests("b"))

    def test_background_exchange_expires_only_what_the_peers_left(self):
        self._check_expiry_follows_the_peers(self.EXPIRING, [True, None])

    def test_explicit_sync_expires_only_what_the_peers_left(self):
        self._check_expiry_follows_the_peers("mem.sync(json_output=True)", 0)

    # A release that deletes every expired working record, also one an older record was replaced by.
    BEFORE_KEEPING = "setattr(mem, '_kept_replacements', lambda con: set())"

    def _on_day(self, name, offset, *calls):
        """``calls`` on the day ``offset`` days after the working records of this test expire."""
        date = (datetime.date.today() + datetime.timedelta(days=21 + offset)).isoformat()
        return self._after_expiry(name, f"[setattr(mem, 'today', lambda: {date!r}), {', '.join(calls)}][-1]")

    def _replaced_by_a_working_record(self):
        ids = []
        for tier in ("durable", "working"):
            added = self._mem("a", "add", tier, "lesson", f"{tier} wording of one plan")
            self.assertEqual(added.returncode, 0, added.stderr)
            ids.append(self._written_id(added))
        self.assertEqual(self._mem("a", "supersede", ids[0], "--by", ids[1]).returncode, 0)
        for name in "ab":
            self.assertEqual(self._sync(name)["status"], "remote-confirmed")
        return ids

    def _assert_chain_kept(self, ids):
        for name in "ab":
            connection = sqlite3.connect(self.stores[name] / "memory.db")
            try:
                self.assertEqual(connection.execute(
                    "SELECT id,tier,status,superseded_by FROM records ORDER BY tier,status DESC").fetchall(),
                    [(ids[0], "durable", "superseded", ids[1]), (ids[1], "durable", "active", None)], name)
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM sync_conflicts WHERE resolved_by IS NULL").fetchone()[0], 0)
            finally:
                connection.close()
        self.assertEqual(self._digests("a"), self._digests("b"))

    def test_a_kept_replacement_reaches_an_older_release_before_it_expires(self):
        ids = self._replaced_by_a_working_record()
        self.assertEqual(self._on_day("a", -1, self.EXPIRING), [True, None])
        self.assertEqual(self._on_day("b", 1, self.BEFORE_KEEPING, self.EXPIRING), [True, None])
        self.assertEqual(self._on_day("a", 2, self.EXPIRING), [True, None])
        self._assert_chain_kept(ids)
        self.assertEqual(self._blocked_results("a") + self._blocked_results("b"), [])

    def test_an_older_release_that_deleted_it_unreached_does_not_take_it_away(self):
        ids = self._replaced_by_a_working_record()
        self.assertEqual(self._on_day("a", -1, self.EXPIRING), [True, None])
        remote, self.remote = self.remote, self.root / "missing-remote.git"
        try:
            self._on_day("b", 1, self.BEFORE_KEEPING, self.EXPIRING)
        finally:
            self.remote = remote
        self.assertEqual([row[0] for row in self._rows("b")], [ids[0]])
        for name in "bab":
            self._on_day(name, 2, self.BEFORE_KEEPING if name == "b" else "None", self.EXPIRING)
        self._assert_chain_kept(ids)
        # The voided deletion is reported until the next change of that record, which settles it.
        self.assertEqual(self._blocked_results("a"), ["blocked"])
        self.assertEqual(self._mem("a", "reinforce", ids[1]).returncode, 0)
        for name in "ab":
            self.assertEqual(self._sync(name)["status"], "remote-confirmed")
            self.assertEqual(self._blocked_results(name), ["blocked-resolved"])

    def test_two_devices_that_keep_it_on_different_days_agree(self):
        ids = self._replaced_by_a_working_record()
        remote, self.remote = self.remote, self.root / "missing-remote.git"
        try:
            self._on_day("a", -2, self.EXPIRING)
            self._on_day("b", 0, self.EXPIRING)
        finally:
            self.remote = remote
        for name in "aba":
            self.assertEqual(self._on_day(name, 1, self.EXPIRING), [True, None])
        self._assert_chain_kept(ids)

    def _check_overlap_settles(self):
        for name in "ba":
            self.assertEqual(self._after_expiry(name, self.EXPIRING), [True, None])
            self.assertEqual(self._rows(name), [])
            self.assertEqual(set(self._blocked_results(name)), {"blocked-resolved"})
        self.assertEqual(self._digests("a"), self._digests("b"))

    def test_expiry_while_the_remote_is_unreachable_settles_on_return(self):
        self._shared_working_records("first", "second")
        self.assertEqual(self._after_expiry("a", self.EXPIRING), [True, None])
        remote, self.remote = self.remote, self.root / "missing-remote.git"
        try:
            self.assertEqual(self._after_expiry("b", self.EXPIRING), [False, "remote-unavailable"])
        finally:
            self.remote = remote
        self.assertEqual(self._rows("b"), [])
        self._check_overlap_settles()

    def test_expiries_that_already_voided_each_other_settle(self):
        record_ids = self._shared_working_records("first", "second")
        self.assertEqual(self._after_expiry("a", self.EXPIRING), [True, None])
        self._after_expiry("b", "mem.lifecycle(apply=True, dup_scan=False)")
        self.assertEqual(self._after_expiry("b", "mem._exchange_run_once(False)"),
                         [False, "blocked-operations"])
        self.assertEqual([row[0] for row in self._rows("b")], sorted(record_ids))
        self._check_overlap_settles()

    def test_failed_expiry_stops_the_exchange_before_it_publishes(self):
        self._shared_working_records("first")
        status = self._after_expiry(
            "a", "(setattr(mem, 'lifecycle', None), mem._exchange_run_once(True), mem._LAST_SYNC_STATUS)[2]")
        self.assertEqual((status["reason"], status["exit_code"]), ("local-phase-failed", 2))
        self.assertEqual(status["phases"]["lifecycle"], "failed")
        self.assertEqual(status["phases"]["remote-push"], "not-reached")

    def test_a_join_counts_unread_operations_as_not_received(self):
        # A newer device's operations this release cannot read were "joined (ok)" beside a missing memory.
        mem = load_module("mem")
        folded = {"phases": {"remote-fold": "ok"}, "quarantine_ids": [], "deferred_ids": []}
        for status, received in (({}, True), ({"reason": "blocked-operations"}, True), ({"phases": {}}, False),
                                 ({"quarantine_ids": ["a" * 64]}, False), ({"deferred_ids": ["b" * 64]}, False)):
            with self.subTest(status=status), mock.patch.object(mem, "_sync_locked", return_value=1), \
                    mock.patch.object(mem, "_LAST_SYNC_STATUS", {**folded, **status}):
                self.assertIs(mem._join_exchange()["received"], received)

    def _assert_access_dates_follow_the_fold(self, name):
        mem, protocol = load_module("mem"), load_module("protocol_v2")
        connection = sqlite3.connect(self.stores[name] / "memory.db")
        try:
            fold = protocol.fold_operations(mem._sync_envelopes(connection))
            live = {row[0] for row in connection.execute("SELECT id FROM records")}
            self.assertEqual(mem._lineage_access_times(connection, live),
                             {rid: fold.records[rid]["last_accessed"] for rid in live})
        finally:
            connection.close()

    def _check_change_beside_a_blocked_deletion(self, *command):
        record_ids = []
        for tier, word in (("working", "replaced"), ("durable", "replacing")):
            added = self._mem("a", "add", tier, "lesson", f"{word} record of both servers")
            self.assertEqual(added.returncode, 0, added.stderr)
            record_ids.append(self._written_id(added))
        replaced, replacing = record_ids
        for name in "ab":
            self._sync(name)
        # Both servers delete the record apart: the deletions block each other.
        for name in "ab":
            self.assertEqual(self._mem(name, "delete", replaced).returncode, 0)
        for name in "aba":
            self._mem(name, "sync", "--json", remote=True)
        # One keeps it, stating its own access date as earlier builds did here,
        # and the other deletes it once more before hearing of that.
        self.assertTrue(self._after_expiry(
            "a", f"(setattr(mem, '_lineage_access_times', lambda *a, **k: {{}}), mem.graduate({replaced!r}))[1]"))
        self.assertEqual(self._mem("b", "delete", replaced).returncode, 0)
        for name in "baba":
            self._mem(name, "sync", "--json", remote=True)
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            connection.execute("UPDATE records SET last_accessed='2099-02-01'")
            connection.commit()
        finally:
            connection.close()
        for name in "ab":
            self._assert_access_dates_follow_the_fold(name)

        changed = self._mem("a", *(word.format(replaced=replaced, replacing=replacing) for word in command))
        self.assertEqual(changed.returncode, 0, changed.stderr + changed.stdout)
        for name in "aba":
            self.assertEqual(self._sync(name)["status"], "remote-confirmed")
        self.assertEqual(self._record_states("a"), self._record_states("b"))
        return {row[0]: row[2] for row in self._record_states("a")}, replaced, replacing

    def test_supersede_beside_a_blocked_deletion_keeps_exchange_open(self):
        states, replaced, replacing = self._check_change_beside_a_blocked_deletion(
            "supersede", "{replaced}", "--by", "{replacing}")
        self.assertEqual(states, {replaced: "superseded", replacing: "active"})

    def test_delete_beside_a_blocked_deletion_keeps_exchange_open(self):
        states, _, replacing = self._check_change_beside_a_blocked_deletion("delete", "{replaced}")
        self.assertEqual(states, {replacing: "active"})

    def test_merge_beside_a_blocked_deletion_keeps_exchange_open(self):
        states, _, replacing = self._check_change_beside_a_blocked_deletion(
            "merge", "--canonical", "{replacing}", "{replaced}", "{replacing}")
        self.assertEqual(states, {replacing: "active"})

    def test_inherited_access_date_is_the_one_the_fold_keeps(self):
        base = load_module("mem")
        protocol = load_module("protocol_v2")
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.execute("CREATE TABLE sync_objects (op_id TEXT, payload_bytes BLOB)")
        connection.execute("CREATE TABLE sync_applied (op_id TEXT, result TEXT)")
        connection.execute("CREATE TABLE sync_frontier (record_id TEXT, op_id TEXT)")

        def put(op_id, result, mutation, heads):
            payload = {"frontiers": [{"record_id": "r", "heads": heads}],
                       "mutations": [{"record_id": "r", **mutation}]}
            connection.execute("INSERT INTO sync_objects VALUES (?,?)",
                               (op_id, protocol.canonical_bytes(payload)))
            connection.execute("INSERT INTO sync_applied VALUES (?,?)", (op_id, result))

        expiry = {"tombstone": {"action": "expire"}}
        put("add", "folded", {"post_state": {"last_accessed": "2026-12-01"}}, [])
        put("edit", "folded", {"post_state": {"last_accessed": "2026-12-09"}}, ["add"])
        put("edit-apart", "local", {"post_state": {"last_accessed": "2026-12-11"}}, ["add"])
        put("expired-b", "blocked:blocked-concurrency", expiry, ["add"])
        put("expired-c", "blocked-resolved:blocked-concurrency:edit", expiry, ["add"])
        put("expired-edit", "blocked:blocked-concurrency", expiry, ["edit"])
        put("replaced", "blocked:blocked-supersession",
            {"post_state": {"last_accessed": "2026-12-20"}}, ["edit"])
        put("removed", "folded", expiry, ["edit"])
        put("added-again", "local", {"post_state": {"last_accessed": "2026-12-15"}}, ["removed"])

        for heads, expected in (
                (["add"], "2026-12-01"),
                (["expired-b", "expired-c"], "2026-12-01"),
                # A newer state beside, or below, a blocked deletion of an older one.
                (["edit", "expired-b"], "2026-12-09"),
                (["expired-b", "expired-edit"], "2026-12-09"),
                # A blocked replacement states a date the fold does not keep.
                (["replaced"], "2026-12-09"),
                (["added-again", "expired-b"], "2026-12-15"),
                (["removed"], None),
                (["edit", "edit-apart"], None)):
            with self.subTest(heads=heads):
                connection.execute("DELETE FROM sync_frontier")
                connection.executemany("INSERT INTO sync_frontier VALUES ('r',?)",
                                       [(head,) for head in heads])
                self.assertEqual(base._lineage_access_times(connection, ["r"]),
                                 {"r": expected} if expected else {})

    def test_doctor_json_is_read_only_and_includes_local_plus_sync_checks(self):
        legacy_store = self.root / "store-legacy-doctor"
        legacy_store.mkdir()
        source = sqlite3.connect(self.stores["a"] / "memory.db")
        target = sqlite3.connect(legacy_store / "memory.db")
        try:
            source.backup(target)
            target.execute("PRAGMA user_version=7")
            target.commit()
        finally:
            target.close()
            source.close()
        self.stores["legacy-doctor"] = legacy_store
        state_root = self.root / "state-legacy-doctor"
        self.assertFalse(state_root.exists())

        result = self._mem("legacy-doctor", "doctor", "--json")
        self.assertIn(result.returncode, {0, 1}, result.stderr + result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status_schema"], 1)
        self.assertIn("sync", payload)
        self.assertIn("migration", payload["sync"])
        self.assertIn("last_failure", payload["sync"]["migration"])
        self.assertIn("sync-v2", {item["name"] for item in payload["diagnostics"]})
        connection = sqlite3.connect(legacy_store / "memory.db")
        try:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0], 7
            )
        finally:
            connection.close()
        self.assertFalse(state_root.exists())

    def test_fresh_epoch_refuses_compatibility_import_without_operation_capture(self):
        dump = self.root / "legacy-import.jsonl"
        dump.write_text(
            json.dumps({"id": "uncaptured-import", "body": "must not enter v2"})
            + "\n",
            encoding="utf-8",
        )
        result = self._mem("a", "import", str(dump))
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        self.assertIn("import refused", result.stderr)
        self.assertEqual(self._rows("a"), [])

    def test_remote_gate_detects_partial_uncaptured_semantic_state(self):
        added = self._mem(
            "a", "add", "durable", "lesson", "captured operation state"
        )
        self.assertEqual(added.returncode, 0, added.stderr + added.stdout)
        record_id = self._written_id(added)
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            connection.execute(
                "UPDATE records SET body='uncaptured old-writer mutation' WHERE id=?",
                (record_id,),
            )
            connection.commit()
        finally:
            connection.close()

        result = self._mem("a", "sync", "--json", remote=True)
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["reason"], "semantic-state-without-v2-objects")
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.remote, "show-ref", "--verify", REF)

    def test_cached_readiness_refuses_an_unrecorded_change(self):
        rid, = self._add_lessons("a", "covered")
        self._sync("a")
        with contextlib.closing(sqlite3.connect(self.stores["a"] / "memory.db")) as con, con:
            con.execute("UPDATE records SET body='unrecorded change' WHERE id=?", (rid,))
        code, status, read = self._measured_sync(
            "a", before="mem.protocol_v2.fold_once = lambda *a: sys.exit(99)")
        self.assertEqual((code, status["reason"], read),
                         (2, "semantic-state-without-v2-objects", 0))

    def test_daily_replay_repairs_a_saved_head_and_doctor_reports_it(self):
        rid, = self._add_lessons("a", "audited")
        self._sync("a")
        digest = self._digests("a")
        with contextlib.closing(sqlite3.connect(self.stores["a"] / "memory.db")) as con, con:
            con.execute("UPDATE sync_fold_records SET heads=?,row_digest=x'00' WHERE record_id=?",
                        ("0" * 64, rid))
            con.execute("UPDATE sync_fold_checkpoint SET audited_at=0")
        self.assertEqual(self._counted_exchange("a")["result"], [True, None])
        self.assertEqual(self._digests("a"), digest)
        with contextlib.closing(sqlite3.connect(self.stores["a"] / "memory.db")) as con:
            self.assertEqual(con.execute("SELECT heads FROM sync_fold_records").fetchone(),
                             tuple(self._stored("a")))
            self.assertGreater(con.execute("SELECT repaired_at FROM sync_fold_checkpoint").fetchone()[0], 0)
        output = self._mem("a", "doctor", remote=True).stdout
        self.assertEqual(sum("exchange-fold-audit: full replay repaired" in line
                             for line in output.splitlines()), 1)
        self.assertEqual(self._counted_exchange("a")["folds"], 0)
        self.assertIn("exchange-fold-audit", self._mem("a", "doctor", remote=True).stdout)
        with contextlib.closing(sqlite3.connect(self.stores["a"] / "memory.db")) as con, con:
            con.execute("UPDATE sync_fold_checkpoint SET audited_at=0")
        self.assertEqual(self._counted_exchange("a")["result"], [True, None])
        self.assertNotIn("exchange-fold-audit", self._mem("a", "doctor", remote=True).stdout)

    def test_daily_replay_checks_an_old_body_without_touching_its_record(self):
        self._add_lessons("a", "body to verify")
        self._sync("a")
        with contextlib.closing(sqlite3.connect(self.stores["a"] / "memory.db")) as con, con:
            op_id, raw = con.execute("SELECT op_id,payload_bytes FROM sync_objects").fetchone()
            con.execute("UPDATE sync_objects SET payload_bytes=? WHERE op_id=?",
                        (raw.replace(b"body to verify", b"body is broken"), op_id))
        self.assertEqual(self._counted_exchange("a")["result"], [True, None])
        with contextlib.closing(sqlite3.connect(self.stores["a"] / "memory.db")) as con, con:
            con.execute("UPDATE sync_fold_checkpoint SET audited_at=0")
        counted = self._counted_exchange("a")
        self.assertFalse(counted["result"][0], counted)

    def test_reading_a_parent_checks_its_stored_body_before_the_audit_is_due(self):
        rid, = self._add_lessons("a", "body of a referenced head")
        for name in "ab":
            self._sync(name)
        prior = self._digests("b")
        with contextlib.closing(sqlite3.connect(self.stores["b"] / "memory.db")) as con, con:
            op_id, raw = con.execute("SELECT op_id,payload_bytes FROM sync_objects").fetchone()
            con.execute("UPDATE sync_objects SET payload_bytes=? WHERE op_id=?",
                        (raw.replace(b"referenced head", b"corrupted head "), op_id))
        self.assertEqual(self._mem("a", "reinforce", rid).returncode, 0)
        self._sync("a")
        self.assertEqual(self._counted_exchange("b")["result"], [False, "sync-invariant-failure"])
        self.assertEqual(self._digests("b"), prior)

    def test_an_exchange_that_stopped_before_its_fold_is_finished_by_the_next(self):
        kept = self._written_id(self._mem("a", "add", "durable", "lesson", "both servers hold this"))
        for name in "ab":
            self.assertEqual(self._sync(name)["status"], "remote-confirmed")
        self.assertEqual(self._mem("a", "delete", kept).returncode, 0)
        received = self._written_id(self._mem("a", "add", "durable", "lesson", "received but not folded"))
        self.assertEqual(self._sync("a")["status"], "remote-confirmed")
        stopped = subprocess.run(
            [sys.executable, "-c",
             f"import os, sys; sys.path.insert(0, {str(MEMORY_DIR)!r}); import mem\n"
             "save = mem._save_fold_checkpoint\n"
             "def interrupted(*args, **kwargs):\n"
             "    save(*args, **kwargs)\n"
             "    os._exit(9)\n"
             "mem._save_fold_checkpoint = interrupted\n"
             "mem.sync(json_output=True)\n"],
            cwd=self.project, env=self._environment("b", remote=True),
            text=True, capture_output=True, timeout=60)
        self.assertEqual(stopped.returncode, 9, stopped.stderr + stopped.stdout)
        self.assertEqual([row[0] for row in self._rows("b")], [kept])

        # The server keeps writing until the next exchange.
        written = self._written_id(self._mem("b", "add", "durable", "lesson", "written after the stop"))
        for name in "ba":
            self.assertEqual(self._sync(name)["status"], "remote-confirmed")
            self.assertEqual([row[0] for row in self._rows(name)], sorted((received, written)))
        self.assertEqual(self._digests("a"), self._digests("b"))

    def test_a_stopped_local_write_never_leaves_a_half_applied_operation(self):
        self._add_lessons("a", "prior to interrupted write")
        self._sync("a")
        ids, rows, digest = self._stored("a"), self._rows("a"), self._digests("a")
        stopped = subprocess.run(
            [sys.executable, "-c",
             f"import os, sys; sys.path.insert(0, {str(MEMORY_DIR)!r}); import mem\n"
             "mem.write_record('durable', 'project', 'lesson', 'record to retry',\n"
             "                 record_id='retried', before_commit=lambda *_: os._exit(9))\n"],
            cwd=self.project, env=self._environment("a", remote=True),
            text=True, capture_output=True, timeout=60)
        self.assertEqual(stopped.returncode, 9, stopped.stderr + stopped.stdout)
        self.assertEqual((self._stored("a"), self._rows("a"), self._digests("a")), (ids, rows, digest))
        retried, = self._add_lessons("a", "record to retry")
        for name in "ab":
            self._sync(name)
        self.assertIn(retried, dict(self._rows("b")))
        self.assertEqual(self._digests("a"), self._digests("b"))

    def test_local_and_received_operations_share_one_append_round(self):
        self._add_lessons("a", "shared base")
        for name in "ab":
            self._sync(name)
        local, = self._add_lessons("a", "local addition")
        incoming, = self._add_lessons("b", "received addition")
        self._sync("b")
        counted = self._counted_exchange("a")
        self.assertEqual((counted["result"], counted["folds"], counted["operations"]),
                         ([True, None], 0, 2))
        self.assertTrue({local, incoming}.issubset(dict(self._rows("a"))))
        self._sync("b")
        self.assertEqual(self._digests("a"), self._digests("b"))

    def test_retrying_an_already_judged_pending_operation_never_revalidates_it(self):
        self._add_lessons("a", "shared before retry")
        self._sync("a")
        self._add_lessons("a", "operation waiting for publish")
        before = "mem.git_exchange_v2.GitExchange.publish_operations = lambda *a, **k: os._exit(9)"
        self.assertEqual(self._measured_sync("a", before=before)[0], 9)
        counted = self._counted_exchange("a")
        self.assertEqual((counted["result"], counted["folds"], counted["operations"]),
                         ([True, None], 0, 0))

    def test_a_write_during_the_readiness_check_does_not_refuse_the_exchange(self):
        self._written_id(self._mem("a", "add", "durable", "lesson", "held before the check"))
        checked = subprocess.run(
            [sys.executable, "-c",
             f"import subprocess, sys; sys.path.insert(0, {str(MEMORY_DIR)!r}); import mem, protocol_v2, sync_v2\n"
             "fold = protocol_v2.fold_operations\n"
             "def busy(operations):\n"
             f"    subprocess.run([sys.executable, {str(MEMORY_DIR / 'mem.py')!r}, 'add', 'durable', 'lesson',\n"
             "                    'written while the check folds'], check=True, stdout=subprocess.DEVNULL)\n"
             "    return fold(operations)\n"
             "protocol_v2.fold_operations = busy\n"
             "con = mem.get_con()\n"
             "print(sync_v2.remote_readiness(con)['reason'], con.in_transaction)\n"],
            cwd=self.project, env=self._environment("a", remote=True),
            text=True, capture_output=True, timeout=60)
        self.assertEqual(checked.stdout.split(), ["None", "False"], checked.stderr)
        self.assertEqual(len(self._rows("a")), 2)

    def _counted_exchange(self, name):
        """One background pass: its result, the sets it folded, and how often it checked each operation."""
        counted = subprocess.run(
            [sys.executable, "-c",
             f"import collections, json, sys; sys.path.insert(0, {str(MEMORY_DIR)!r}); import mem\n"
             "import protocol_v2 as p\n"
             "folded, checked = [], collections.Counter()\n"
             "fold, check = p._fold_operations_unchecked, p._validate_payload\n"
             "def counted_fold(classified):\n"
             "    folded.append(tuple(sorted(classified.operations)))\n"
             "    return fold(classified)\n"
             "def counted_check(payload):\n"
             "    checked[p.canonical_bytes(payload)] += 1\n"
             "    return check(payload)\n"
             "p._fold_operations_unchecked, p._validate_payload = counted_fold, counted_check\n"
             "result = mem._exchange_run_once(True)\n"
             "out = {'result': result, 'folds': len(folded), 'sets': len(set(folded)),\n"
             "       'checks': max(checked.values(), default=0), 'operations': len(checked)}\n"
             "last, p._LAST_FOLD = getattr(p, '_LAST_FOLD', None), None\n"
             "raw = [op.raw for op in last.classification.operations.values()] if last else []\n"
             "out['unchanged'] = bool(last) and p.fold_operations(raw).as_dict() == last.as_dict()\n"
             "print(json.dumps(out))\n"],
            cwd=self.project, env=self._environment(name, remote=True),
            text=True, capture_output=True, timeout=60)
        self.assertEqual(counted.returncode, 0, counted.stderr)
        return json.loads(counted.stdout.splitlines()[-1])

    def test_an_exchange_folds_each_history_once_and_checks_each_operation_once(self):
        for word in ("first", "second", "third"):
            self._written_id(self._mem("a", "add", "durable", "lesson", f"{word} lesson of server a"))
        alone = {"result": [True, None], "folds": 1, "sets": 1, "checks": 1, "operations": 3, "unchanged": True}
        self.assertEqual(self._counted_exchange("a"), alone)
        # Server b sends one of its own and receives three: what it held, and the union.
        self._written_id(self._mem("b", "add", "durable", "lesson", "lesson of server b"))
        mixed = {**alone, "folds": 2, "sets": 2, "operations": 4}
        self.assertEqual(self._counted_exchange("b"), mixed)
        self.assertEqual(self._sync("a")["status"], "remote-confirmed")
        self.assertEqual(self._digests("a"), self._digests("b"))

    def test_the_kept_fold_is_compared_with_the_records_every_time(self):
        record_id = self._written_id(self._mem("a", "add", "durable", "lesson", "captured lesson"))
        sync, protocol = load_module("sync_v2"), load_module("protocol_v2")
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        self.addCleanup(connection.close)
        self.addCleanup(setattr, protocol, "_LAST_FOLD", None)
        self.assertTrue(sync.bootstrap_state(connection)["semantic_state_covered"])
        kept = protocol._LAST_FOLD
        for body, covered in (("changed by an old writer", False), ("captured lesson", True)):
            connection.execute("UPDATE records SET body=? WHERE id=?", (body, record_id))
            self.assertIs(sync.bootstrap_state(connection)["semantic_state_covered"], covered)
            self.assertIs(protocol._LAST_FOLD, kept)
        # A stored payload that lost its final newline is still refused.
        connection.execute("UPDATE sync_objects SET payload_bytes=substr(payload_bytes,1,length(payload_bytes)-1)")
        self.assertFalse(sync.bootstrap_state(connection)["semantic_state_covered"])

    def test_doctor_says_how_much_waits_and_since_when(self):
        for word in ("first", "second", "third"):
            self._written_id(self._mem("a", "add", "durable", "lesson", f"{word} lesson not sent yet"))
        connection = sqlite3.connect(self.stores["a"] / "memory.db")
        try:
            connection.execute("UPDATE sync_outbox SET queued_at=strftime('%Y-%m-%dT%H:%M:%fZ','now','-150 seconds') "
                               "WHERE op_id=(SELECT MIN(op_id) FROM sync_outbox)")
            connection.commit()
        finally:
            connection.close()
        self.assertIn("  [WARN] sync-v2: queued-offline: unconfirmed-outbox (3 waiting, oldest 2 min)\n",
                      self._mem("a", "doctor", remote=True).stdout)

    # ---------- the exchange reads only what this device does not have ----------
    def _measured_sync(self, name, limit=None, before=""):
        """One ``sync``: exit code, status, and how many operation files it read."""
        ran = subprocess.run(
            [sys.executable, "-c",
             f"import os, sys; sys.path.insert(0, {str(MEMORY_DIR)!r}); import mem\n"
             "exchange = mem.git_exchange_v2\n"
             f"if {limit!r}: exchange.MAX_TREE_BYTES = {limit!r}\n"
             "read, blobs = [], exchange.GitExchange._batch_blobs\n"
             "def each(stream):\n"
             "    for raw in stream:\n"
             "        read.append(1)\n"
             "        yield raw\n"
             "def counted(self, oids):\n"
             "    got = blobs(self, oids)\n"
             "    if not isinstance(got, dict):   # an earlier release returns them together\n"
             "        return each(got)\n"
             "    read.extend(got)\n"
             "    return got\n"
             "exchange.GitExchange._batch_blobs = counted\n"
             f"{before}\n"
             "code = mem.sync(json_output=True)\n"
             "print(len(read))\nsys.exit(code)\n"],
            cwd=self.project, env=self._environment(name, remote=True),
            text=True, capture_output=True, timeout=60)
        lines = ran.stdout.splitlines()
        if not lines:
            return ran.returncode, {}, None
        return ran.returncode, json.loads(lines[-2]), int(lines[-1])

    def _add_lessons(self, name, *words):
        return [self._written_id(self._mem(name, "add", "durable", "lesson", f"{word} lesson of {name}"))
                for word in words]

    def _stored(self, name):
        connection = sqlite3.connect(self.stores[name] / "memory.db")
        try:
            return {row[0] for row in connection.execute("SELECT op_id FROM sync_objects")}
        finally:
            connection.close()

    def _remote_files(self):
        return {path: (git(self.remote, "cat-file", "blob", f"{REF}:{path}") + "\n").encode("utf-8")
                for path in git(self.remote, "ls-tree", "-r", "--name-only", REF).split()}

    def _put_remote(self, files):
        tip = git(self.remote, "rev-parse", REF)
        entries = {path: ("100644", content) for path, content in files.items()}
        git(self.remote, "update-ref", REF, commit_bare_tree(self.remote, entries, parent=tip))

    def test_only_the_operations_this_device_lacks_are_read(self):
        self._add_lessons("a", "first", "second", "third", "fourth", "fifth", "sixth")
        self._sync("a")
        self._sync("b")
        for name in "ab":
            self.assertEqual(self._measured_sync(name)[::2], (0, 0))
        self._add_lessons("a", "seventh")
        self._sync("a")
        # What has piled up is past the limit; what is new is not.
        code, status, read = self._measured_sync("b", limit=3000)
        self.assertEqual((code, status["status"], read), (0, "remote-confirmed", 1), status)
        self.assertEqual(self._rows("a"), self._rows("b"))

    def test_more_than_one_read_holds_is_received_in_parts_and_finished_after_a_stop(self):
        self._add_lessons("a", "first", "second", "third", "fourth", "fifth", "sixth")
        self._sync("a")
        stop = ("store, parts = mem._store_operations, []\n"
                "def stopping(operations, **kwargs):\n"
                "    store(operations, **kwargs)\n"
                "    os._exit(9)\n"
                "mem._store_operations = stopping")
        self.assertEqual(self._measured_sync("b", limit=3000, before=stop)[0], 9)
        kept = self._stored("b")
        self.assertTrue(0 < len(kept) < 6, kept)
        self.assertEqual(self._rows("b"), [])
        code, status, read = self._measured_sync("b", limit=3000)
        self.assertEqual((code, status["status"]), (0, "remote-confirmed"), status)
        self.assertEqual(self._stored("b"), self._stored("a"))
        self.assertEqual(self._rows("b"), self._rows("a"))
        self.assertEqual(self._digests("b"), self._digests("a"))
        # Only the rest was read: once to judge it and once to store it, after the two first parts.
        self.assertLess(read, 3 * (6 - len(kept)) + 1)

    def test_one_wrong_file_leaves_nothing_of_its_batch_in_the_store(self):
        shared = self._add_lessons("a", "shared")
        self._sync("a")
        self._sync("b")
        self._add_lessons("b", "unsent")
        unsent = next(iter(self._stored("b") - self._stored("a")))
        start, files = git(self.remote, "rev-parse", REF), self._remote_files()
        held = next(iter(files))
        stored_parent = held.rsplit("/", 1)[-1][:-len(".json")]

        def op(number, **how):
            return make_operation(replica_id="7" * 32, counter=number,
                                  record_id=f"record-peer-{number}", body=f"peer body {number}", **how)

        def entry(*operations):
            return {operation_path(item["op_id"]): canonical_bytes(item) for item in operations}

        good = entry(*(op(number) for number in range(1, 7)))
        twin = make_operation(replica_id="7" * 32, counter=1, record_id="record-twin", body="same dot")
        stranger = op(20, parents=[stored_parent], frontier=[stored_parent], project_key="project-other")
        cases = {
            "name and content differ": {**good, operation_path("f" * 64): canonical_bytes(op(21))},
            "one device counter twice": {**good, **entry(twin)},
            "a parent in another project": {**good, **entry(stranger)},
            "a listed path changed": {**good, held: canonical_bytes(op(22))},
            "a listed path deleted": {path: raw for path, raw in good.items()},
            "a foreign path": {**good, "protocol/v2/ops/note.txt": b"note\n"},
            "another content under an id this device holds": {**good, operation_path(unsent): canonical_bytes(op(23))},
        }
        before = self._stored("b")
        for name, added in cases.items():
            for limit in (None, 3000):
                with self.subTest(case=name, limit=limit):
                    git(self.remote, "update-ref", REF, start)
                    kept = {} if name == "a listed path deleted" else files
                    self._put_remote({**kept, **added})
                    code, status, _read = self._measured_sync("b", limit=limit)
                    self.assertEqual((code, status["status"]), (2, "hard-failure"), status)
                    self.assertEqual(self._stored("b"), before)
        git(self.remote, "update-ref", REF, start)
        self._put_remote({**files, **good})
        self.assertEqual(self._measured_sync("b", limit=3000)[0], 0)
        self.assertLess(before, self._stored("b"))
        self.assertIn(shared[0], {row[0] for row in self._rows("b")})

    def test_a_missing_parent_or_an_unknown_kind_still_holds_back_the_next_rounds(self):
        self._add_lessons("a", "shared")
        self._sync("a")
        self._sync("b")
        parent = make_operation(replica_id="7" * 32, counter=1, record_id="record-late", body="first")
        child = make_operation(replica_id="7" * 32, counter=2, record_id="record-late", body="second",
                               parents=[parent["op_id"]], frontier=[parent["op_id"]])
        future = make_operation(replica_id="6" * 32, counter=1, record_id="record-future",
                                body="later release", kind="future-kind")
        for name, added, release in (("deferred", child, parent), ("quarantined", future, None)):
            with self.subTest(name):
                self._add_lessons("b", f"waits behind {name}")
                self._put_remote({**self._remote_files(), operation_path(added["op_id"]): canonical_bytes(added)})
                tree = git(self.remote, "ls-tree", "-r", "--name-only", REF)
                first = self._measured_sync("b")
                again = self._measured_sync("b")
                self.assertNotEqual(first[0], 0, first)
                self.assertEqual((again[0], again[1]["status"], again[1]["reason"]),
                                 (first[0], first[1]["status"], first[1]["reason"]))
                self.assertEqual(first[2], again[2] + 1)   # the new file; after it only b's own is read
                self.assertEqual(git(self.remote, "ls-tree", "-r", "--name-only", REF), tree)
                self.assertIn("rendered", self._outbox_states("b"))
                if release:
                    self.assertEqual(first[1]["reason"], "deferred-operations")
                    self._put_remote({**self._remote_files(),
                                      operation_path(release["op_id"]): canonical_bytes(release)})
                    released = self._measured_sync("b")
                    self.assertEqual((released[0], released[1]["status"]), (0, "remote-confirmed"), released)

    def test_supersede_merge_delete_and_restore_converge(self):
        source = self._mem(
            "a", "add", "durable", "lesson", "superseded source state",
            "--headline", "source",
        )
        target = self._mem(
            "a", "add", "durable", "lesson", "supersede target state",
            "--headline", "target",
        )
        self.assertEqual(source.returncode, 0, source.stderr)
        self.assertEqual(target.returncode, 0, target.stderr)
        source_id = self._written_id(source)
        target_id = self._written_id(target)
        superseded = self._mem("a", "supersede", source_id, "--by", target_id)
        self.assertEqual(superseded.returncode, 0, superseded.stderr)
        self._sync("a")
        self._sync("b")
        self.assertEqual(self._record_states("a"), self._record_states("b"))
        source_state = next(row for row in self._record_states("b") if row[0] == source_id)
        self.assertEqual(source_state[2:5], ("superseded", target_id, target_id))

        merge_results = [
            self._mem(
                "a", "add", "durable", "lesson",
                f"merge member {number} carries a durable distinct synchronization fixture",
                "--headline", f"merge-{number}",
            )
            for number in range(3)
        ]
        for result in merge_results:
            self.assertEqual(result.returncode, 0, result.stderr)
        merge_ids = [self._written_id(result) for result in merge_results]
        merged = self._mem(
            "a", "merge", "--canonical", merge_ids[0], *merge_ids
        )
        self.assertEqual(merged.returncode, 0, merged.stderr + merged.stdout)
        self._sync("a")
        self._sync("b")
        self.assertEqual(self._record_states("a"), self._record_states("b"))
        self.assertFalse(
            {merge_ids[1], merge_ids[2]} & {row[0] for row in self._record_states("b")}
        )

        for name in ("a", "b"):
            previous = self._record_states(name)
            rejected = self._mem(name, "restore", merge_ids[1])
            self.assertEqual(rejected.returncode, 1, rejected.stderr + rejected.stdout)
            self.assertIn("--include-superseded", rejected.stdout)
            self.assertEqual(self._record_states(name), previous)
        next_record = self._mem("b", "add", "durable", "lesson", "An independent decision after a merge.")
        self.assertEqual(next_record.returncode, 0, next_record.stderr)
        self._sync("b")
        self._sync("a")
        self.assertIn(self._written_id(next_record), {row[0] for row in self._record_states("a")})

        deleted = self._mem("a", "delete", merge_ids[0])
        self.assertEqual(deleted.returncode, 0, deleted.stderr + deleted.stdout)
        self._sync("a")
        self._sync("b")
        self.assertNotIn(merge_ids[0], {row[0] for row in self._record_states("b")})
        connection = sqlite3.connect(self.stores["b"] / "memory.db")
        try:
            graveyard = connection.execute(
                "SELECT destructive_op_id,effective,restored_by "
                "FROM sync_graveyard WHERE record_id=? "
                "ORDER BY recorded_at DESC,destructive_op_id DESC LIMIT 1",
                (merge_ids[0],),
            ).fetchone()
            self.assertIsNotNone(graveyard)
            self.assertEqual(graveyard[1:], (1, None))
            destructive_op_id = graveyard[0]
        finally:
            connection.close()

        # The peer that received the tombstone has no compatibility graveyard
        # file. It must reconstruct the exact prior state from immutable causal
        # operations and be able to author the restore itself.
        restored = self._mem("b", "restore", merge_ids[0])
        self.assertEqual(restored.returncode, 0, restored.stderr + restored.stdout)
        self._sync("b")
        self._sync("a")
        self.assertEqual(self._record_states("a"), self._record_states("b"))
        self.assertIn(merge_ids[0], {row[0] for row in self._record_states("b")})
        for name in ("a", "b"):
            connection = sqlite3.connect(self.stores[name] / "memory.db")
            try:
                restored_by = connection.execute(
                    "SELECT restored_by FROM sync_graveyard "
                    "WHERE destructive_op_id=? AND record_id=?",
                    (destructive_op_id, merge_ids[0]),
                ).fetchone()
                self.assertIsNotNone(restored_by)
                self.assertRegex(restored_by[0], r"^[0-9a-f]{64}$")
            finally:
                connection.close()


class MemFoldCarryTest(unittest.TestCase):
    replicas = ("1" * 32, "2" * 32, "3" * 32)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.mem = load_module("mem")
        self.protocol = self.mem.protocol_v2

    @contextlib.contextmanager
    def store(self, name):
        directory = self.root / name
        with mock.patch.multiple(self.mem, STORE=directory, DB=directory / "memory.db"), \
                mock.patch.dict(os.environ, {"MEM_STORE": str(directory), "MEM_EXCHANGE_AUTO": "0"}):
            yield

    def operation(self, replica, counter, rid, body, heads=(), **kwargs):
        return make_operation(replica_id=self.replicas[replica], counter=counter,
                              record_id=rid, body=body, parents=heads, frontier=heads, **kwargs)

    def batch(self, operations, **kwargs):
        snapshot = SimpleNamespace(operations={item["op_id"]: item for item in operations},
                                   tip="1" * 40)
        return self.mem._ingest_and_fold_snapshot(snapshot, REF, **kwargs)

    def state(self, con):
        queries = (
            "SELECT * FROM records ORDER BY id",
            "SELECT project_key,record_id,op_id,source FROM sync_frontier ORDER BY 1,2,3",
            "SELECT op_id,result,diagnostic_id FROM sync_applied ORDER BY 1",
            "SELECT op_id,replica_id,counter,project_key,kind,object_path,payload_bytes,classification "
            "FROM sync_objects ORDER BY 1",
            "SELECT * FROM sync_parents ORDER BY 1,2",
            "SELECT * FROM sync_outbox ORDER BY 1",
            "SELECT project_key,record_id,op_id,diagnostic_id,provisional,variant_bytes,resolved_by "
            "FROM sync_conflicts ORDER BY 1,2,3",
            "SELECT op_id,classification,diagnostic_id,detail_code,payload_bytes,cleared_by "
            "FROM sync_quarantine ORDER BY 1",
            "SELECT destructive_op_id,record_id,tombstone_bytes,effective,restored_by "
            "FROM sync_graveyard ORDER BY 1,2",
            "SELECT * FROM sync_transactional_graveyard ORDER BY 1,2",
            "SELECT remote_ref,fetched_tip,folded_tip,object_set_digest,materialized_digest,status "
            "FROM sync_peer_state",
        )
        return [con.execute(query).fetchall() for query in queries]

    def compare_round(self, name, seen, incoming):
        seen.extend(incoming)
        with self.store(name):
            result = self.batch(incoming)
            with contextlib.closing(self.mem.get_con()) as con:
                actual = self.state(con)
                checkpoint = self.mem._checkpoint_rows(con)
        with self.store(name + "-oracle"):
            self.mem._store_operations({item["op_id"]: item for item in incoming})
            folded = self.protocol.fold_operations(seen)
            with contextlib.closing(self.mem.get_con()) as con, con:
                con.execute("BEGIN IMMEDIATE")
                self.mem._apply_fold(con, folded, "1" * 40, REF)
                expected = self.state(con)
        self.assertEqual(actual, expected)
        self.assertEqual(checkpoint, self.mem._full_fold_rows(folded))
        self.assertEqual(result.accepted_set_digest, folded.accepted_set_digest)
        self.assertEqual(result.materialized_digest, folded.materialized_digest)
        # Compare against the original single canonical object encoding too.
        materialized = {
            "frontiers": {rid: list(heads) for rid, heads in folded.frontiers.items()},
            "records": folded.records,
            "conflicts": {rid: conflict.as_dict() for rid, conflict in folded.conflicts.items()},
            "blocked": {op_id: diagnostic.code for op_id, diagnostic in folded.blocked.items()},
            "tombstones": folded.tombstones,
            "supersession_graph": folded.supersession_graph,
        }
        self.assertEqual(result.materialized_digest,
                         hashlib.sha256(self.protocol._canonical_unbounded(materialized)).hexdigest())
        return isinstance(result, self.mem._CarriedFold)

    def test_three_replicas_match_full_replay_after_each_arrival(self):
        left = record_post_state("left", "first left record")
        right = record_post_state("right", "first right record")
        multi = self.protocol.build_operation({
            **payload(replica_id=self.replicas[0], counter=1, record_id="left", body=""),
            "frontiers": {"left": (), "right": ()},
            "mutations": [{"record_id": state["id"], "mutation_ordinal": 0, "post_state": state}
                          for state in (left, right)],
        })
        edit = self.operation(1, 1, "left", "edited left record", (multi["op_id"],))
        edited = edit["payload"]["mutations"][0]["post_state"]
        rename = self.protocol.build_operation({
            **multi["payload"], "counter": 2, "schema_minor": 1, "kind": "rekey",
            "namespace_parents": [], "parents": [edit["op_id"], multi["op_id"]],
            "frontiers": {"left": [edit["op_id"]], "right": [multi["op_id"]]},
            "provenance": {"source": "project-new"},
            "mutations": [{"record_id": state["id"], "mutation_ordinal": 0,
                           "post_state": {**state, "cwd_origin": "project-new"}}
                          for state in (edited, right)],
        })
        # Only the right record still has the older multi-record operation as a head.
        seed = self.operation(2, 2, "removed", "prior to deletion")
        delete = self.operation(2, 3, "removed", None, (seed["op_id"],), kind="tombstone",
                                prior_state=seed["payload"]["mutations"][0]["post_state"])
        edit2 = self.operation(1, 2, "timeline", "second version")
        edit3 = self.operation(1, 3, "timeline", "third version", (edit2["op_id"],))
        edit4 = self.operation(1, 4, "timeline", "fourth version", (edit3["op_id"],))
        via_alias = self.protocol.build_operation({
            **payload(replica_id=self.replicas[2], counter=4, record_id="right",
                      body="updated under the linked name", project_key="project-new",
                      frontier=[rename["op_id"]]),
            "schema_minor": 1, "namespace_parents": [rename["op_id"]],
            "provenance": {"source": "project-new"},
        })
        orders = (
            ([multi, seed, edit2], [edit], [rename], [edit4, delete, edit3], [via_alias]),
            ([rename, edit4], [edit, seed], [multi, edit3], [via_alias], [delete, edit2]),
            ([seed, multi], [delete, edit], [edit2, rename], [edit3, via_alias], [edit4]),
        )
        paths = []
        for device, batches in enumerate(orders):
            seen = []
            paths.append([self.compare_round(str(device), seen, batch) for batch in batches])
        self.assertEqual(paths[0], [False, True, True, True, True])
        self.assertEqual(paths[1], [False, False, False, False, False])
        self.assertEqual(paths[2], [False, True, True, True, True])

    def test_fallbacks_and_a_new_record_while_conflict_stays_open(self):
        base = self.operation(0, 1, "shared", "before")
        alternative = self.operation(1, 1, "shared", "branch one", (base["op_id"],))
        concurrent = self.operation(2, 1, "shared", "branch two", (base["op_id"],))
        child = self.operation(1, 2, "shared", "child on a non-unique frontier", (alternative["op_id"],))
        independent = self.operation(0, 2, "other", "independent")
        unavailable = self.operation(0, 3, "missing", "child first", ("f" * 64,))
        unsupported = self.protocol.build_operation({
            **payload(replica_id=self.replicas[2], counter=2, record_id="future", body="unknown"),
            "kind": "future-kind",
        })
        seen = []
        for batch, fast in (([base], False), ([alternative], True), ([concurrent], False),
                            ([child], False), ([independent], True), ([unavailable], False)):
            self.assertEqual(self.compare_round("branches", seen, batch), fast)
        seen = []
        self.assertFalse(self.compare_round("unsupported", seen, [base]))
        self.assertFalse(self.compare_round("unsupported", seen, [unsupported]))
        seen = []
        self.assertFalse(self.compare_round("version", seen, [base]))
        with self.store("version"), contextlib.closing(self.mem.get_con()) as con, con:
            con.execute("UPDATE sync_fold_checkpoint SET version=-1")
        self.assertFalse(self.compare_round("version", seen, [alternative]))
        self.assertTrue(self.compare_round("version", seen, [independent]))

    def test_restore_replays_beside_chained_edges(self):
        first, second, third = (
            self.operation(0, index, rid, rid)
            for index, rid in enumerate(("first", "second", "third"), 1)
        )

        def supersede(source, target, counter):
            left = source["payload"]["mutations"][0]["post_state"]
            right = target["payload"]["mutations"][0]["post_state"]
            src, dst = left["id"], right["id"]
            return self.protocol.build_operation({
                **source["payload"], "counter": counter, "kind": "supersede",
                "parents": [source["op_id"], target["op_id"]],
                "frontiers": {src: [source["op_id"]], dst: [target["op_id"]]},
                "mutations": [
                    {"record_id": src, "mutation_ordinal": 0,
                     "edge": {"source": src, "target": dst, "scope": "project-alpha"},
                     "post_state": {**left, "status": "superseded", "canonical_id": dst,
                                    "superseded_by": dst}},
                    {"record_id": dst, "mutation_ordinal": 0, "post_state": right},
                ],
            })

        first_edge = supersede(first, second, 4)
        kept = {**first_edge, "payload": {**first_edge["payload"],
                "mutations": [item for item in first_edge["payload"]["mutations"]
                              if item["record_id"] == "second"]}}
        second_edge = supersede(kept, third, 5)
        state = third["payload"]["mutations"][0]["post_state"]
        deleted = self.operation(0, 6, "third", None, (second_edge["op_id"],),
                                 kind="tombstone", prior_state=state)
        restored = self.protocol.build_operation({
            **third["payload"], "counter": 7, "kind": "restore",
            "parents": [deleted["op_id"]], "frontiers": {"third": (deleted["op_id"],)},
            "mutations": [{**third["payload"]["mutations"][0], "target_op_id": deleted["op_id"]}],
        })
        seen = []
        for batch, fast in (([first, second, third], False), ([first_edge], True),
                            ([second_edge], True), ([deleted], True), ([restored], False)):
            self.assertEqual(self.compare_round("edges", seen, batch), fast)

    def compare_edges(self, name, counters, *steps):
        history, seen = EdgeHistory(counters), []
        self.compare_round(name, seen, [history.put(rid, rid) for rid in "abcd"])
        for number, (fast, action, *records) in enumerate(steps):
            with self.subTest(name=name, step=number):
                self.assertEqual(self.compare_round(name, seen, [getattr(history, action)(*records)]), fast)

    def test_an_edge_that_only_adds_to_the_graph_is_carried(self):
        self.compare_edges("two sources", range(1, 99), (True, "supersede", "a", "b"), (True, "supersede", "c", "b"))
        self.compare_edges("chain", range(1, 99), (True, "supersede", "a", "b"), (True, "supersede", "b", "d"))
        self.compare_edges("onto a source", range(1, 99), (True, "supersede", "b", "d"),
                           (True, "put", "b", "active again"), (True, "supersede", "c", "b"))
        self.compare_edges("merged", range(1, 99), (True, "merge", "b", "a"), (True, "merge", "b", "c"),
                           (True, "merge", "d", "b"))

    def test_a_second_edge_from_a_source_and_a_cycle_replay(self):
        # The later edge is judged first or last, depending on its counter.
        for order, counters in (("later first", range(1, 99)), ("later last", range(99, 1, -1))):
            for shape, edge in (("same source", ("a", "c")), ("cycle", ("b", "a"))):
                rest = "d" if shape == "same source" else "c"
                self.compare_edges(f"{shape} {order}", counters, (True, "supersede", "a", "b"),
                                   (True, "put", "a", "active again"), (False, "supersede", *edge),
                                   # One edge is refused now. Clean records carry on beside it.
                                   (True, "put", rest, "still clean"), (True, "put", "e", "new"),
                                   (True, "supersede", "e", rest), (False, "put", "a", "touches the refused edge"))

    def test_the_daily_replay_reports_wrong_saved_digests_and_a_clean_one_ends_the_report(self):
        counters = iter(range(1, 99))

        def audit(damage="", waiting=True):
            incoming = [self.operation(0, number, f"record-{number}", "body")
                        for number in ([next(counters)] if waiting else [])]
            seen.extend(incoming)
            with contextlib.closing(self.mem.get_con()) as con, con:
                con.execute("UPDATE sync_fold_checkpoint SET audited_at=0" + damage)
            self.batch(incoming, audit=True)
            folded = self.protocol.fold_operations(seen)
            with contextlib.closing(self.mem.get_con()) as con:
                saved = self.mem.sync_v2.fold_checkpoint(con)
            self.assertEqual((saved.accepted_set_digest, saved.materialized_digest),
                             (folded.accepted_set_digest, folded.materialized_digest))
            self.assertGreater(saved.audited_at, 0)
            return saved.repaired_at is not None

        seen = [self.operation(0, next(counters), "first", "body")]
        with self.store("digests"):
            self.batch(seen)
            for waiting in (False, True):
                self.assertFalse(audit(waiting=waiting))
                for column in ("materialized_digest", "accepted_set_digest"):
                    with self.subTest(column=column, waiting=waiting):
                        self.assertTrue(audit(f",{column}='{'0' * 64}'", waiting))
                        self.assertFalse(audit(waiting=waiting))


if __name__ == "__main__":
    unittest.main()
