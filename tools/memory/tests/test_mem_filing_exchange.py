#!/usr/bin/env python3
"""Filing exchange through the memory CLI and a temporary bare remote."""

from __future__ import annotations

import os
import sys

os.environ.pop("DISPATCH_DEFAULTS_CONFIG", None)
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)),
             "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import hashlib
from itertools import permutations
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from helpers import MEMORY_DIR, commit_bare_tree, git, init_bare, load_module


MEM = MEMORY_DIR / "mem.py"
REF = "refs/heads/memory-v2"
FILING_REF = REF + "-filing/"
PROJECT = "git:example.invalid/example/memory"
PARTS = "## General\n- Alpha: first\n- Gamma: third\n## Window (audience:main)\n- Beta: second"
WITHOUT_GAMMA = "## General\n- Alpha: first\n## Window (audience:main)\n- Beta: second"
T0 = "2026-05-01T00:00:00.000000Z"
T1 = "2026-05-02T00:00:00.000000Z"
T2 = "2026-05-03T00:00:00.000000Z"


class FilingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="memory-filing-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.assertTrue(self.root.is_relative_to(Path(tempfile.gettempdir()).resolve()))
        print(f"filing fixture: remote, homes and stores are under {self.root}", flush=True)
        self.remote = init_bare(self.root / "remote.git")
        self.trace = None
        self.project = self.root / "project"
        self.project.mkdir()
        git(self.project, "init")
        git(self.project, "remote", "add", "origin", "https://example.invalid/example/memory.git")

    def environment(self, device, *, auto="0"):
        home = self.root / device
        home.mkdir(exist_ok=True)
        env = {name: value for name, value in os.environ.items()
               if not name.startswith(("MEM_", "AGENT_", "CODEX_", "GIT_", "XDG_"))}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / "config"),
                   XDG_STATE_HOME=str(home / "state"), XDG_DATA_HOME=str(home / "data"),
                   XDG_CACHE_HOME=str(home / "cache"), GIT_CONFIG_GLOBAL=os.devnull,
                   MEM_STORE=str(home / "store"), MEM_PROJECTS=str(home / "projects"),
                   MEM_SYNC_DIR=str(home / "exchange.git"), MEM_SYNC_REMOTE="1",
                   MEM_SYNC_REMOTE_URL=str(self.remote), MEM_SYNC_REF=REF, MEM_EXCHANGE_AUTO=auto,
                   MEM_DUMP_COMMIT="0")
        if self.trace is not None:
            env["PATH"] = str(self.trace.parent) + os.pathsep + env["PATH"]
        return env

    def command(self, device, *args, source=MEM, auto="0"):
        return subprocess.run([sys.executable, str(source), *args], cwd=self.project,
                              env=self.environment(device, auto=auto),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)

    def mem(self, device, *args, **kwargs):
        result = self.command(device, *args, **kwargs)
        self.assertEqual(result.returncode, 0, (args, result.stdout.decode(), result.stderr.decode()))
        return result.stdout

    @contextmanager
    def connect(self, device):
        with closing(sqlite3.connect(self.root / device / "store" / "memory.db")) as con, con:
            yield con

    def initialize(self, *devices):
        sync = load_module("sync_v2")
        for device in devices:
            self.mem(device, "index", "--rebuild")
            with self.connect(device) as con:
                con.execute("BEGIN IMMEDIATE")
                sync.initialize_fresh_v2_epoch(con, "filing-fixture", proof="empty-store-proof")
                sync.activate_v2_only_fence(con, "filing-fixture", fence_proof="test-proof",
                                            operator_authorized=True)

    def sync(self, device, **kwargs):
        return json.loads(self.mem(device, "sync", "--json", **kwargs))

    def seed(self, device, body, *args, source=MEM):
        result = self.mem(device, "add", "durable", "decision", body, *args, source=source)
        return re.search(rb"^\[write\].+ (\S+)$", result, re.MULTILINE).group(1).decode()

    def seed_list(self, device, *, scope="project", body=PARTS):
        self.mem(device, "add", "durable", "convention", body, "--scope", scope,
                 "--source", "project-parts", "--tags", "reach:search-only:parts-list")

    def file(self, device, rid, *, part=None, title=None, batch="filed", at=T0,
             project=PROJECT, mode="structure"):
        structure = load_module("structure")
        with self.connect(device) as con:
            basis = structure.record_basis(con, rid)
            self.assertIsNotNone(basis)
            if part is not None:
                structure._ensure_part_tables(con)
                con.execute("INSERT INTO structure_part VALUES (?,?,?,?,?,?,?,?)",
                            (rid, part, structure.part_key(part), batch, project, mode, basis, at))
            if title is not None:
                structure._ensure_title_tables(con)
                con.execute("INSERT INTO structure_title VALUES (?,?,?,?,?,?,?)",
                            (rid, title, batch, project, mode, basis, at))

    def filed(self, device, rid, *, global_scope=False, source=MEM):
        scope = ("--global",) if global_scope else ("--project", PROJECT)
        rows = json.loads(self.mem(device, "view", "list", *scope, "--json", source=source))["records"]
        row = next(entry for entry in rows if entry["id"] == rid)
        return row["parts"], row["short_title"]

    def file_topics(self, device, rid, *topics, batch="filed-topics", at=T0):
        structure = load_module("structure")
        with self.connect(device) as con:
            self.assertEqual(structure.add_inferred(
                con, rid, batch, project_key=PROJECT, mode="structure",
                basis=structure.record_basis(con, rid), topics=topics,
            )["topics"], list(topics))
            con.execute("UPDATE structure_inferred SET created=? WHERE record_id=? AND batch=?", (at, rid, batch))

    def classify_topics(self, device, batch, rid, topics, *, candidates=(), auto="0", source=MEM):
        with self.connect(device) as con:
            bases = load_module("structure").bases_of(con, [rid, *candidates])
        inputs = self.root / f"{device}-{batch}-input.json"
        actions = self.root / f"{device}-{batch}-actions.json"
        inputs.write_text(json.dumps({
            "schema_version": 1, "mode": "structure", "cwd": str(self.project),
            "records": [{"id": record} for record in bases], "bases": bases,
        }), encoding="utf-8")
        actions.write_text(json.dumps({
            "schema_version": 1, "batch_id": batch,
            "actions": [{"kind": "classify", "record_id": rid, "topics": topics, "candidates": candidates}],
        }), encoding="utf-8")
        return self.mem(device, "tidy-apply", str(actions), "--input", str(inputs),
                        "--cwd", str(self.project), auto=auto, source=source)

    def pair(self, body="Put this kiln decision in a part."):
        self.initialize("a", "b")
        self.seed_list("a")
        rid = self.seed("a", body)
        self.sync("a")
        self.sync("b")
        return rid

    def list_action(self, device, batch, rid, kind, *, auto="0", **fields):
        with self.connect(device) as con:
            basis = load_module("structure").record_basis(con, rid)
        actions = self.root / f"{device}-{batch}.json"
        actions.write_text(json.dumps({
            "schema_version": 1, "mode": "user-list", "batch_id": batch,
            "answer": {"question": "S4:0123abcd", "date": "2026-12-24"},
            "actions": [{"kind": kind, "record_id": rid, "basis": basis, **fields}],
        }), encoding="utf-8")
        return self.mem(device, "tidy-apply", str(actions), "--cwd", str(self.project), auto=auto)

    def filing_ref(self, device):
        with self.connect(device) as con:
            return FILING_REF + con.execute("SELECT replica_id FROM sync_replica WHERE active=1").fetchone()[0]

    def tip(self, ref):
        return git(self.remote, "rev-parse", "--verify", ref)

    def replace_snapshot(self, device, blob, *, path="filing.jsonl", mode="100644"):
        commit = commit_bare_tree(self.remote, {path: (mode, blob)})
        git(self.remote, "update-ref", self.filing_ref(device), commit)
        return commit

    def trace_remote(self, *, reject_new_fetch_option=False):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        self.trace = bin_dir / "calls"
        git_bin = shutil.which("git")
        wrapper = bin_dir / "git"
        # Only the filing advertisement is redirected to a missing bare repository.
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "for verb in ('ls-remote', 'fetch', 'push'):\n"
            "    if verb not in args:\n"
            "        continue\n"
            "    filing = '--no-auto-gc' in args or any('-filing/' in arg for arg in args)\n"
            f"    with open({str(self.trace)!r}, 'a', encoding='ascii') as log:\n"
            "        print(('filing ' if filing else 'records ') + verb, file=log)\n"
            f"    if {reject_new_fetch_option!r} and verb == 'fetch' and '--no-write-fetch-head' in args:\n"
            "        print('unknown option: --no-write-fetch-head', file=sys.stderr)\n"
            "        sys.exit(129)\n"
            f"    if verb == 'ls-remote' and filing and Path({str(self.root / 'offline')!r}).exists():\n"
            f"        args[args.index({str(self.remote)!r})] = {str(self.root / 'missing.git')!r}\n"
            f"os.execv({git_bin!r}, [{git_bin!r}, *args])\n",
            encoding="utf-8")
        wrapper.chmod(0o700)

    def calls(self):
        calls = self.trace.read_text(encoding="ascii").splitlines()
        self.trace.write_text("", encoding="ascii")
        return calls

    def record_snapshot(self, device):
        with self.connect(device) as con:
            rows = tuple(con.execute("SELECT * FROM records ORDER BY id"))
            counts = tuple(con.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                           for name in ("sync_objects", "sync_outbox"))
            version = con.execute("PRAGMA user_version").fetchone()[0]
        dump = self.root / device / "store" / "dump.jsonl"
        return rows, counts, version, dump.read_bytes()

    def test_one_device_files_and_other_reads(self):
        self.initialize("a", "b")
        self.seed_list("a")
        rid = self.seed("a", "Put this kiln decision in a part.")
        self.file("a", rid, part="Alpha", title="Kiln decision")
        self.sync("a")
        self.sync("b")
        self.assertEqual(self.filed("a", rid), (["Alpha"], "Kiln decision"))
        self.assertEqual(self.filed("b", rid), (["Alpha"], "Kiln decision"))

    def test_related_and_graph_use_winning_topics_in_all_stores(self):
        self.initialize("a", "b", "c")
        seed = self.seed("a", "The kiln door gets a thicker seal before the next firing.")
        related = self.seed("a", "Replace the ceramic gasket at the end of the month.")
        different = self.seed("a", "Order two bags of grog for the shelf supports.")
        for device in "abc":
            self.sync(device)
        self.file_topics("a", seed, "Kiln seals")
        self.file_topics("a", related, "Kiln seals")
        self.file_topics("a", different, "Kiln seals", at=T1)
        self.file_topics("b", different, "Shelf supports")
        for device in "abcabc":
            self.sync(device)

        structure = load_module("structure")
        for device in "abc":
            with self.connect(device) as con:
                self.assertEqual(structure.tables_exist(con), device != "c")
                self.assertEqual(structure.inferred_of(con, different)["topics"],
                                 [("Shelf supports", "filed-topics")])
            with self.subTest(device=device, surface="recall"):
                output = self.mem(device, "recall", "thicker seal", "--no-touch").decode()
                self.assertIn("## related", output)
                section = output.split("## related", 1)[1]
                self.assertIn(f"…_{related[-6:]} · Kiln seals", section)
                self.assertNotIn(different[-6:], section)
                self.assertEqual(sum(line.startswith("  [") for line in section.splitlines()), 1)
            with self.subTest(device=device, surface="graph"):
                path = self.root / f"graph-{device}.json"
                self.mem(device, "structure", "graph", "--out", str(path))
                doc = json.loads(path.read_text(encoding="utf-8"))
                edges = [edge for edge in doc["edges"] if edge["kind"] == "topic" and edge["basis"] == "inferred"]
                self.assertEqual(sorted(Counter(edge["target"] for edge in edges).values()), [1, 2])
                self.assertEqual(len({edge["source"] for edge in edges}), 3)

    def test_previous_topic_names_survive_filing(self):
        self.initialize("a", "b")
        legacy = self.seed("a", "The worker preamble is rebuilt before every launch.")
        current = self.seed("a", "Keep the introduction short for handoffs.")
        for device in "ab":
            self.sync(device)
        # Model a topic already stored by a release that allowed this name.
        self.file_topics("a", legacy, "system prompt", batch="old-topic")
        self.classify_topics("a", "current-topic", current, ["system prompt"])
        self.assertEqual(self.sync("a")["phases"]["remote-filing"], "ok")
        self.assertEqual(self.sync("b")["phases"]["remote-filing"], "ok")
        for args in (("topics",), ("topics", "system prompt"), ("recall", "--topic", "system prompt", "--no-touch")):
            with self.subTest(args=args):
                a, b = (self.mem(device, *args) for device in "ab")
                self.assertEqual(a, b)
                self.assertIn(b"system prompt", b)
                if len(args) > 1:
                    self.assertIn(legacy.encode(), b)
                    self.assertIn(current.encode(), b)

    def test_topics_wake_exchange_reach_all_readers_and_undo_only_at_origin(self):
        self.initialize("a", "b")
        rid = self.seed("a", "The kiln door gets a thicker seal before the next firing.")
        candidate = self.seed("a", "Clean the sample trays before weighing the clay.")
        self.sync("a")
        self.sync("b")
        before = {device: self.record_snapshot(device) for device in "ab"}
        commands = (("topics",), ("topics", "Kiln seals"), ("recall", "--topic", "Kiln seals", "--no-touch"),
                    ("structure", "report", "--json"))

        def reads(device):
            return [self.mem(device, *args) for args in commands]

        before_reads = reads("b")
        self.assertIn(b"classified 1", self.classify_topics("a", "topic-only", rid, ["Kiln seals", "Ceramics"],
                                                           auto="inline"))
        self.assertEqual(self.sync("b")["phases"]["remote-filing"], "ok")
        answers = reads("b")
        self.assertEqual(answers, reads("a"))
        self.assertIn(b"Kiln seals", answers[0])
        for answer in answers[1:3]:
            self.assertIn(f"{rid}:".encode(), answer)
            self.assertIn(" · inferred".encode(), answer)
        counts = json.loads(answers[3])["structure"]["projectActive"]
        self.assertEqual((counts["withSubjectTopic"], counts["withInferredTopicOnly"]), (1, 1))
        structure = load_module("structure")
        with self.connect("b") as con:
            self.assertEqual(structure.inferred_of(con, rid), {
                "topics": [("Kiln seals", "topic-only"), ("Ceramics", "topic-only")], "candidates": []})
            offered = structure.select_unclassified(load_module("mem"), con, PROJECT, limit=10)
            self.assertEqual(offered, [candidate])
            self.assertFalse(structure.tables_exist(con))  # Received rows work without a local classify.
            # A v1 reader remembered the same tip while skipping its topic rows.
            con.execute("DELETE FROM structure_received_filing WHERE kind='topic'")
            con.execute("UPDATE structure_filing_peers SET reader_version=1")
        tip = self.tip(self.filing_ref("a"))
        self.assertEqual(self.sync("b")["phases"]["remote-filing"], "ok")
        self.assertEqual(self.tip(self.filing_ref("a")), tip)
        self.assertEqual(reads("b"), answers)
        for flags in ((), ("--classification-only",)):
            other = self.command("b", "tidy-undo", "topic-only", *flags)
            self.assertEqual(other.returncode, 1)
            self.assertEqual(len((other.stdout + other.stderr).splitlines()), 1)
            self.assertIn(b"another device", other.stdout)
        self.mem("a", "tidy-undo", "topic-only", auto="inline")
        self.sync("b")
        for device in "ab":
            self.assertEqual(reads(device), before_reads)
            self.assertEqual(self.record_snapshot(device), before[device])
        print("topic-only round trip: 2 inferred labels on 1 record; undo: 0 labels")

    def test_conflicting_topics_use_one_writer_for_all_exchange_orders(self):
        self.initialize("a", "b", "c")
        orders = [*permutations("ab"), *permutations("abc")]
        ids = [self.seed("a", f"Check kiln lining sample number {n}.") for n in range(len(orders))]
        tied = self.seed("a", "Check kiln lining for a timestamp and batch tie.")
        for device in "abc":
            self.sync(device)
            self.file_topics(device, tied, "Tied answer " + device)
        structure = load_module("structure")
        for order, rid in zip(orders, ids):
            with self.subTest(order=order):
                self.file_topics("a", rid, "Losing later answer", batch="losing-time", at=T1)
                self.file_topics("b", rid, "Winning earlier topic", batch="early-batch")
                self.file_topics("b", rid, "Winning later topic", batch="another-batch", at=T2)
                if "c" in order:
                    self.file_topics("c", rid, "Losing batch tie", batch="later-batch")
                for device in order + order[:-1]:
                    self.sync(device)
                winner = min(order, key=self.filing_ref)
                for device in order:
                    with self.connect(device) as con:
                        self.assertEqual(structure.inferred_of(con, rid)["topics"], [
                            ("Winning earlier topic", "early-batch"), ("Winning later topic", "another-batch")])
                        self.assertEqual(structure.inferred_of(con, tied)["topics"],
                                         [("Tied answer " + winner, "filed-topics")])
                    self.assertNotIn(rid.encode(), self.mem(device, "topics", "Losing later answer"))
        print("topic conflict cases: 2 two-device and 6 three-device exchange orders")

    def test_received_topics_use_local_validation_and_cap(self):
        self.initialize("a", "b")
        rid = self.seed("a", "Kiln measurements document the thickness of the shell.")
        candidate = self.seed("a", "Clean the ceramic samples before measuring the shell.")
        self.sync("a")
        self.sync("b")
        structure = load_module("structure")
        with self.connect("b") as con:
            basis = structure.record_basis(con, rid)
        valid = ["가" * 60, *(f"Kiln batch {n}" for n in range(structure.MAX_INFERRED_TOPICS))]
        invalid = ["a", "가" * 61, "Kiln\x9b control", "Kiln\u202e hidden", "password: synthetic-example-secret"]
        self.classify_topics("a", "local-validation", rid, [*invalid, valid[0]], candidates=[candidate])
        with self.connect("a") as con:
            self.assertEqual(structure.inferred_of(con, rid), {
                "topics": [(valid[0], "local-validation")], "candidates": [(candidate, "local-validation")]})
        self.assertEqual(self.sync("a")["phases"]["remote-filing"], "ok")
        blob = git(self.remote, "show", self.filing_ref("a") + ":filing.jsonl")
        self.assertEqual([json.loads(line)[0] for line in blob.splitlines()[1:]], ["part", "topic"])
        lines = [["topic", rid, value, "received", PROJECT, "structure", key, T0]
                 for value, key in [("Stale fingerprint", "0" * 64), *((value, basis) for value in invalid + valid)]]
        lines.append(["topic", rid, "Other project", "received", "another-project", "structure", basis, T0])
        self.replace_snapshot("a", b"hearting-memory-filing 1\n" +
                              b"".join(json.dumps(line).encode() + b"\n" for line in lines))
        self.assertEqual(self.sync("b")["phases"]["remote-filing"], "ok")
        with self.connect("b") as con:
            stored = {value for (value,) in con.execute("SELECT value FROM structure_received_filing")}
            self.assertEqual(stored, set(valid) | {"Stale fingerprint", "Other project"})
            self.assertEqual(structure.inferred_of(con, rid)["topics"],
                             [(name, "received") for name in valid[:structure.MAX_INFERRED_TOPICS]])

    def test_path_edit_carries_the_winning_topics_without_combining_answers(self):
        rid = self.pair("Find the kiln report at ./old/report.md after measuring the shell.")
        self.file_topics("a", rid, "Kiln seals", "Ceramics", batch="origin-topics")
        self.file_topics("b", rid, "Losing local topic", at=T1)
        self.sync("a")
        self.sync("b")
        self.list_action("b", "move-topics", rid, "place", old_place="./old/report.md", new_place="./new/report.md")
        self.sync("b")
        self.mem("a", "tidy-undo", "origin-topics", auto="inline")
        self.sync("a")
        self.sync("b")
        for device in "ab":
            shown = self.mem(device, "show", rid)
            self.assertIn(b"./new/report.md", shown)
            self.assertIn(b"Kiln seals, Ceramics", shown)
            self.assertNotIn(b"Losing local topic", shown)

    def test_shared_part_reaches_the_same_worker_on_both_devices(self):
        self.initialize("a", "b")
        self.seed_list("a", scope="global",
                       body="## field: code\n- Alpha: in the field\n## Window (audience:main)\n- Beta: own window")
        field = "Write the unit next to each measured result."
        window = "Check which window is open before leaving."
        for n, body in enumerate((field, window)):
            self.mem("a", "add", "durable", "preference", body, "--scope", "global", "--source", f"rule-{n}")
        self.sync("a")
        self.sync("b")

        def boot(device):
            return self.mem(device, "bootstrap-context", "--cwd", str(self.project),
                            "--topic", "field:code", "--turn", "filing-fixture")

        self.assertIn(window.encode(), boot("b"))
        for body, part in ((field, "Alpha"), (window, "Beta")):
            with self.connect("a") as con:
                rid, = con.execute("SELECT id FROM records WHERE body=?", (body,)).fetchone()
            self.file("a", rid, part=part, project="global")
        self.sync("a")
        self.sync("b")
        a, b = boot("a"), boot("b")
        self.assertEqual(a, b)
        self.assertIn(field.encode(), b)
        self.assertIn(b"matched: part of field:code", b)
        self.assertNotIn(window.encode(), b)

    def test_conflicts_converge_for_every_two_and_three_device_order(self):
        self.initialize("a", "b", "c")
        self.seed_list("a")
        orders = [*permutations("ab"), *permutations("abc")]
        ids = [self.seed("a", f"File sample number {n} about kiln temperatures.") for n in range(len(orders))]
        for device in "abc":
            self.sync(device)
        for order, rid in zip(orders, ids):
            with self.subTest(order=order):
                self.file("a", rid, part="Alpha", title="Later title", batch="early-batch", at=T1)
                self.file("b", rid, part="Beta", title="First title", batch="early-batch", at=T0)
                self.file("b", rid, part="Gamma", batch="early-batch", at=T0)
                if "c" in order:
                    # Same timestamp, later batch. The parts and titles of c both lose the tie.
                    self.file("c", rid, part="Alpha", title="Tied title", batch="later-batch", at=T0)
                for device in order + order[:-1]:
                    self.sync(device)
                for device in order:
                    self.assertEqual(self.filed(device, rid), (["Gamma", "Beta"], "First title"))
        print("converged exchange orders: 2 two-device, 6 three-device")

    def test_equal_time_and_batch_use_replica_id(self):
        rid = self.pair()
        self.file("a", rid, part="Alpha", title="First answer")
        self.file("b", rid, part="Beta", title="Second answer")
        self.sync("a")
        self.sync("b")
        self.sync("a")
        expected = ((["Alpha"], "First answer") if self.filing_ref("a") < self.filing_ref("b")
                    else (["Beta"], "Second answer"))
        for device in "ab":
            self.assertEqual(self.filed(device, rid), expected)

    def test_user_choices_use_created_and_wake_exchange(self):
        rid = self.pair()
        self.file("a", rid, part="Alpha", at=T0)
        self.sync("a")
        self.sync("b")
        # A real user-list action on a device with no local part.
        before = self.record_snapshot("b")
        self.list_action("b", "chosen", rid, "refile", parts=["Beta"], auto="inline")
        self.assertEqual(self.record_snapshot("b"), before)
        self.sync("a")
        self.assertEqual(self.filed("a", rid), (["Beta"], None))
        # A row inserted later on disk still loses when it was chosen earlier in time.
        with self.connect("b") as con:
            chosen, = con.execute("SELECT created FROM structure_part WHERE batch='chosen'").fetchone()
        earlier = datetime.fromisoformat(chosen[:-1] + "+00:00") - timedelta(seconds=1)
        self.file("a", rid, part="Gamma", batch="later-insert", mode="user-list",
                  at=earlier.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        self.file("a", rid, part="Alpha", batch="last-insert", mode="user-list",
                  at=(earlier - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        self.sync("a")
        self.sync("b")
        self.assertEqual(self.filed("b", rid), (["Beta"], None))
        self.assertEqual(self.filed("a", rid), (["Beta"], None))
        # The device's own command removes its row and exposes the earlier choice.
        self.mem("b", "tidy-undo", "chosen", auto="inline")
        self.sync("a")
        self.assertEqual(self.filed("a", rid), (["Gamma"], None))
        self.assertEqual(self.filed("b", rid), (["Gamma"], None))

    def test_filing_only_wakeup_does_not_expire_working_records(self):
        rid = self.pair()
        wrote = self.mem("a", "add", "working", "thread", "A past working record to keep during filing.")
        working = re.search(rb"^\[write\].+ (\S+)$", wrote, re.MULTILINE).group(1).decode()
        script = (
            "import os\nos.environ.pop('DISPATCH_DEFAULTS_CONFIG', None)\n"
            "from pathlib import Path\n"
            f"assert Path(os.environ['MEM_STORE']).resolve().is_relative_to(Path({str(self.root)!r}))\n"
            "print('expiry fixture store:', os.environ['MEM_STORE'])\n"
            "import mem\n"
            "con = mem.get_con()\n"
            "with con:\n"
            "    con.execute('BEGIN IMMEDIATE')\n"
            f"    con.execute(\"UPDATE records SET expires='2000-01-01' WHERE id=?\", ({working!r},))\n"
            f"    mem._capture_v2_operation(con, 'put', post_ids=[{working!r}], reason='expiry-fixture')\n"
            "con.close()\n"
        )
        env = self.environment("a")
        env["PYTHONPATH"] = str(MEMORY_DIR)
        subprocess.run([sys.executable, "-c", script], cwd=self.project, env=env, check=True, timeout=30)
        for device in "ab":
            self.mem(device, "_exchange-worker", "--window", "0")
        before = self.record_snapshot("a")
        self.assertIn(working, {row[0] for row in before[0]})
        self.list_action("a", "filing-only", rid, "refile", parts=["Beta"], auto="inline")
        self.assertEqual(self.record_snapshot("a"), before)
        self.mem("b", "_exchange-worker", "--window", "0")
        self.assertEqual(self.filed("b", rid), (["Beta"], None))

    def test_explicit_head_beats_automatic_on_a_peer(self):
        self.initialize("a", "b")
        self.seed_list("a")
        body = "Remember this deliberately filed kiln decision."
        rid = self.seed("a", body, "--source", "kiln-rule", "--head", "Beta")
        self.sync("a")
        self.sync("b")
        self.file("b", rid, part="Alpha", batch="auto", at=T0)
        self.sync("b")
        self.sync("a")
        for device in "ab":
            self.assertEqual(self.filed(device, rid), (["Beta"], None))

    def test_undo_only_on_origin_and_record_state_is_unchanged(self):
        rid = self.pair()
        before = {device: self.record_snapshot(device) for device in "ab"}
        self.file("a", rid, part="Alpha", title="Kiln decision", batch="undo-origin")
        self.sync("a")
        self.sync("b")
        self.assertEqual(self.filed("b", rid), (["Alpha"], "Kiln decision"))
        for flags in ((), ("--classification-only",)):
            other = self.command("b", "tidy-undo", "undo-origin", *flags)
            self.assertEqual(other.returncode, 1)
            self.assertEqual(len((other.stdout + other.stderr).splitlines()), 1)
            self.assertIn(b"another device", other.stdout)
            self.assertEqual(self.filed("b", rid), (["Alpha"], "Kiln decision"))
        self.mem("a", "tidy-undo", "undo-origin", auto="inline")
        self.sync("b")
        for device in "ab":
            self.assertEqual(self.filed(device, rid), ([], None))
            self.assertEqual(self.record_snapshot(device), before[device])
            rows, counts, version, dump = before[device]
            records = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
            print(f"{device}: records={len(rows)}/{len(records)}B sha256={hashlib.sha256(records).hexdigest()} "
                  f"objects/outbox={counts} schema={version} dump={len(dump)}B sha256={hashlib.sha256(dump).hexdigest()}")
        print("undo: peer reported one line, both removed the two filing rows")

    def test_project_rekey_keeps_filings_and_review_across_devices(self):
        self.initialize("a", "b")
        self.seed_list("a")
        local = self.seed("a", "A local kiln decision for the renamed project.")
        chosen = self.seed("a", "A personally selected project part.")
        peer = self.seed("a", "A peer filed project decision.")
        self.file("a", local, part="Alpha", title="Kiln decision", batch="old-batch")
        self.file_topics("a", local, "Kiln notes", batch="old-batch")
        self.file("a", chosen, part="Gamma", batch="user-choice", mode="user-list")
        self.sync("a")
        self.sync("b")
        self.file("b", peer, part="Beta", batch="peer-batch")
        self.sync("b")
        self.sync("a")
        structure = load_module("structure")
        with self.connect("a") as con:
            basis = structure.record_basis(con, local)
            row = (local, "review-batch", PROJECT, "structure", basis, "unclassified")
            structure.review_write(con, [row])
            structure.part_review_write(con, [row], ["Alpha", "Beta", "Gamma"])
            structure.title_review_write(con, [row])

        def reads(device, project):
            rows = json.loads(self.mem(device, "view", "list", "--project", project, "--json"))["records"]
            return {r["id"]: (r["parts"], r["short_title"]) for r in rows if r["id"] in (local, chosen, peer)}

        before = reads("a", PROJECT)
        self.assertEqual(before, reads("b", PROJECT))
        self.assertEqual(before[local], (["Alpha"], "Kiln decision"))
        self.assertEqual(before[chosen][0], ["Gamma"])
        self.assertEqual(before[peer][0], ["Beta"])
        with self.connect("a") as con:
            self.assertEqual([v for v, _ in structure.inferred_of(con, local)["topics"]], ["Kiln notes"])
        shutil.rmtree(self.project / ".git")
        (self.project / ".claude-project-id").write_text("filing-move\n", encoding="utf-8")
        moved = json.loads(self.mem("a", "reattribute", "--folder", "--from", PROJECT, "--apply", "--json"))
        migration = moved["migrations"][0]["migration_id"]
        new = "id:filing-move"
        self.assertEqual(reads("a", new), before)
        with self.connect("a") as con:
            self.assertEqual([v for v, _ in structure.inferred_of(con, local)["topics"]], ["Kiln notes"])
            now = structure.record_basis(con, local)
            for table, expected in ((structure.REVIEW_TABLE, now),
                                    (structure.TITLE_REVIEW_TABLE, now),
                                    (structure.PART_REVIEW_TABLE, structure._part_basis(now, ["Alpha", "Beta", "Gamma"]))):
                self.assertEqual(con.execute(f"SELECT project_key,basis FROM {table} WHERE record_id=?", (local,)).fetchone(), (new, expected))
        self.sync("a")
        self.sync("b")
        self.assertEqual(reads("b", new), before)
        with self.connect("b") as con:
            self.assertEqual([v for v, _ in structure.inferred_of(con, local)["topics"]], ["Kiln notes"])
        self.mem("a", "reattribute", "--undo", migration, "--json")
        self.sync("a")
        self.sync("b")
        for device in "ab":
            self.assertEqual(reads(device, PROJECT), before)
            with self.connect(device) as con:
                self.assertEqual([v for v, _ in structure.inferred_of(con, local)["topics"]], ["Kiln notes"])
        with self.connect("a") as con:
            basis = structure.record_basis(con, local)
            for table, expected in ((structure.REVIEW_TABLE, basis),
                                    (structure.TITLE_REVIEW_TABLE, basis),
                                    (structure.PART_REVIEW_TABLE, structure._part_basis(basis, ["Alpha", "Beta", "Gamma"]))):
                self.assertEqual(con.execute(f"SELECT project_key,basis FROM {table} WHERE record_id=?", (local,)).fetchone(), (PROJECT, expected))
        moved = json.loads(self.mem("a", "reattribute", "--folder", "--from", PROJECT, "--apply", "--json"))
        self.mem("a", "tidy-undo", "old-batch")
        self.assertEqual(reads("a", new)[local], ([], None))
        with self.connect("a") as con:
            self.assertEqual(structure.inferred_of(con, local)["topics"], [])

    def test_path_edit_carries_the_received_answer(self):
        rid = self.pair("Find the kiln report at ./old/report.md after the test.")
        self.file("b", rid, part="Alpha", title="Local title", at=T2)
        self.file("a", rid, part="Beta", title="Kiln report", batch="before-move")
        self.sync("a")
        self.sync("b")
        self.assertEqual(self.filed("b", rid), (["Beta"], "Kiln report"))
        self.list_action("b", "move", rid, "place", old_place="./old/report.md", new_place="./new/report.md")
        self.sync("b")
        self.sync("a")
        self.assertEqual(self.filed("a", rid), (["Beta"], "Kiln report"))
        self.mem("a", "tidy-undo", "before-move", auto="inline")
        self.sync("b")
        for device in "ab":
            self.assertIn(b"./new/report.md", self.mem(device, "show", rid))
            self.assertEqual(self.filed(device, rid), (["Beta"], "Kiln report"))
        self.mem("b", "tidy-undo", "move")
        self.assertIn(b"./old/report.md", self.mem("b", "show", rid))
        self.assertEqual(self.filed("b", rid), (["Alpha"], "Local title"))

    def test_user_choice_survives_a_move_undo_and_a_reverse_move(self):
        self.initialize("a", "b")
        self.seed_list("a")
        old, new = "./old/report.md", "./new/report.md"
        for reverse in ("undo", "move-back"):
            with self.subTest(reverse=reverse):
                rid = self.seed("a", f"Find the kiln report for {reverse} at {old} after the test.")
                self.file("a", rid, part="Beta", batch=f"earlier-{reverse}", at=T0)
                self.sync("a")
                self.sync("b")
                self.file("b", rid, part="Alpha", batch=f"later-{reverse}", at=T2)
                self.assertEqual(self.filed("b", rid)[0], ["Beta"])
                self.list_action("b", f"move-{reverse}", rid, "place", old_place=old, new_place=new)
                self.list_action("b", f"choice-{reverse}", rid, "refile", parts=["Gamma"])
                self.assertEqual(self.filed("b", rid)[0], ["Gamma"])
                if reverse == "undo":
                    self.mem("b", "tidy-undo", f"move-{reverse}")
                else:
                    self.list_action("b", reverse, rid, "place", old_place=new, new_place=old)
                for body_path in (old, new):
                    if body_path == new:
                        self.list_action("b", f"again-{reverse}", rid, "place", old_place=old, new_place=new)
                    self.sync("b")
                    self.sync("a")
                    for device in "ab":
                        self.assertIn(body_path.encode(), self.mem(device, "show", rid))
                        self.assertEqual(self.filed(device, rid)[0], ["Gamma"])
                    print(f"{reverse}, then {body_path}: both devices keep Gamma")
                self.mem("b", "tidy-undo", f"choice-{reverse}")
                self.sync("b")
                self.sync("a")
                for device in "ab":
                    self.assertEqual(self.filed(device, rid)[0], ["Beta"])

    def check_choice_undo_after_returning(self, *, undo_move):
        old, new = "./old/report.md", "./new/report.md"
        rid = self.pair(f"Find the kiln report at {old} after the test.")
        self.file("a", rid, part="Beta", batch="a-auto", at=T0)
        if undo_move:
            self.file("b", rid, part="Alpha", batch="b-auto", at=T2)

        def exchange():
            self.sync("b")
            self.sync("a")
            self.sync("b")

        self.sync("a")
        exchange()
        self.list_action("a", "my-choice", rid, "refile", parts=["Gamma"])
        exchange()
        self.list_action("b", "move", rid, "place", old_place=old, new_place=new)
        exchange()
        if undo_move:
            self.mem("b", "tidy-undo", "move")
        else:
            self.list_action("a", "move-back", rid, "place", old_place=new, new_place=old)
        exchange()
        for device in "ab":
            self.assertIn(old.encode(), self.mem(device, "show", rid))
            self.assertEqual(self.filed(device, rid)[0], ["Gamma"])
        self.mem("a", "tidy-undo", "my-choice")
        exchange()
        self.assertEqual({device: self.filed(device, rid)[0] for device in "ab"},
                         {"a": ["Beta"], "b": ["Beta"]})

    def test_choice_undo_after_the_original_device_moves_back(self):
        self.check_choice_undo_after_returning(undo_move=False)

    def test_choice_undo_after_the_other_device_undoes_its_move(self):
        self.check_choice_undo_after_returning(undo_move=True)

    def parts_input(self, device, batch):
        script = (
            "import os\nos.environ.pop('DISPATCH_DEFAULTS_CONFIG', None)\n"
            "from pathlib import Path\n"
            f"assert Path(os.environ['MEM_STORE']).resolve().is_relative_to(Path({str(self.root)!r}))\n"
            "import json, mem, structure, memory_structure\n"
            f"print(json.dumps(memory_structure.build_input(mem, structure, {str(self.project)!r}, {batch!r}, "
            "size=25, include_reviewed=False)))\n"
        )
        env = self.environment(device)
        env["PYTHONPATH"] = os.pathsep.join((str(MEMORY_DIR), str(MEMORY_DIR.parents[1] / "utilities")))
        result = subprocess.run([sys.executable, "-c", script], cwd=self.project, env=env,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_removed_names_do_not_hide_eligible_automatic_parts(self):
        self.initialize("a", "b")
        self.seed_list("a")
        plain, head, unfiled, chosen, mixed = (
            self.seed("a", f"Remember to check the kiln for the {case} example.", "--topic", "kiln checks")
            for case in ("plain", "authored", "unfiled", "user-chosen", "mixed"))
        self.file("a", plain, part="Gamma", at=T0)
        for rid in (head, unfiled, mixed):
            self.file("a", rid, part="Gamma", batch="h-example", at=T2)
        self.file("a", mixed, part="Beta", at=T2)
        self.list_action("a", "choose-gamma", chosen, "refile", parts=["Gamma"])
        self.sync("a")
        self.sync("b")
        for rid in (plain, head, chosen, mixed):
            self.file("b", rid, part="Alpha", at=T1)
        self.sync("b")
        self.sync("a")
        for device in "ab":
            before = {rid: self.filed(device, rid)[0] for rid in (plain, head, unfiled, chosen, mixed)}
            self.assertEqual(list(before.values()), [["Gamma"], ["Gamma"], ["Gamma"], ["Gamma"], ["Gamma", "Beta"]])

        self.seed_list("a", body=WITHOUT_GAMMA)
        self.sync("a")
        self.sync("b")
        for device in "ab":
            for rid in (plain, head, mixed):
                with self.subTest(device=device, record=rid):
                    self.assertEqual(self.filed(device, rid)[0], ["Alpha"])
                    self.assertIn(b": Alpha", self.mem(device, "show", rid))
            for rid in (unfiled, chosen):
                self.assertEqual(self.filed(device, rid)[0], [])

        batch = "tail-after-name-removal"
        doc = self.parts_input("b", batch)
        self.assertEqual(doc["fill"], "parts")
        offered = {row["id"] for row in doc["records"]}
        with self.subTest(path="tidy input"):
            self.assertEqual(offered & {plain, head, mixed, unfiled, chosen}, {unfiled})
        inputs, actions = self.root / "tidy-input.json", self.root / "tidy-actions.json"
        inputs.write_text(json.dumps(doc), encoding="utf-8")
        actions.write_text(json.dumps({"schema_version": 1, "batch_id": batch, "actions": [
            {"kind": "classify", "record_id": unfiled, "parts": ["Beta"]}]}), encoding="utf-8")
        output = self.mem("b", "tidy-apply", str(actions), "--input", str(inputs), "--cwd", str(self.project))
        self.assertIn(b"classified 1", output)
        self.sync("b")
        self.sync("a")
        for device in "ab":
            self.assertEqual(self.filed(device, unfiled)[0], ["Beta"])
        self.assertEqual(self.parts_input("b", "after-refile")["fill"], "titles")
        print("removed names: eligible Alpha on both devices, a new Beta is visible, the user choice still suppresses Alpha")

    def test_filing_exchanges_with_git_that_rejects_the_new_fetch_option(self):
        rid = self.pair()
        self.file("a", rid, part="Alpha", title="Kiln decision")
        self.sync("a")
        self.file("b", rid, title="B title", at=T2)
        before = self.tip(self.filing_ref("b"))
        self.trace_remote(reject_new_fetch_option=True)
        result = self.sync("b")
        self.assertEqual((result["status"], result["exit_code"], result["phases"]["remote-filing"]),
                         ("remote-confirmed", 0, "ok"))
        self.assertNotEqual(self.tip(self.filing_ref("b")), before)
        self.assertEqual(self.filed("b", rid), (["Alpha"], "Kiln decision"))
        calls = [call for call in self.calls() if call.startswith("filing ")]
        self.assertEqual(calls, ["filing ls-remote", "filing fetch", "filing push"])
        print("Git 2.25 option mock:", calls)

    def test_filing_receive_survives_rejected_publish(self):
        rid = self.pair()
        self.file("a", rid, part="Alpha", title="Kiln decision")
        self.sync("a")
        hook = self.remote / "hooks" / "update"
        hook.write_text('#!/bin/sh\ncase "$1" in *-filing/*) exit 1;; esac\n', encoding="utf-8")
        hook.chmod(0o700)
        prior_records, prior_filing = self.tip(REF), self.tip(self.filing_ref("b"))
        record = self.seed("b", "A new record while filing pushes are refused.")
        self.file("b", rid, title="B title", at=T2)
        result = self.sync("b")
        self.assertEqual((result["status"], result["exit_code"], result["phases"]["remote-push"],
                          result["phases"]["remote-filing"]), ("remote-confirmed", 0, "ok", "failed"))
        self.assertNotEqual(self.tip(REF), prior_records)
        self.assertEqual(self.tip(self.filing_ref("b")), prior_filing)
        self.assertEqual(self.filed("b", rid), (["Alpha"], "Kiln decision"))
        self.sync("a")
        self.assertEqual(self.filed("a", record), ([], None))
        hook.unlink()
        self.assertEqual(self.sync("b")["phases"]["remote-filing"], "ok")
        self.assertNotEqual(self.tip(self.filing_ref("b")), prior_filing)
        print("receive after denied push: Alpha and Kiln decision; records remote-confirmed/0, filing failed then ok")

    def test_only_changed_tips_are_fetched_and_outage_keeps_the_snapshot(self):
        rid = self.pair()
        self.file("a", rid, part="Alpha", title="Kiln decision")
        self.sync("a")
        self.sync("b")
        self.trace_remote()
        tips = [self.tip(self.filing_ref(device)) for device in "ab"]
        normal = self.sync("b")
        calls = self.calls()
        self.assertEqual(calls.count("filing ls-remote"), 1)
        self.assertEqual([call for call in calls if call.startswith("filing ")], ["filing ls-remote"])
        self.assertEqual([self.tip(self.filing_ref(device)) for device in "ab"], tips)
        self.assertEqual(git(self.remote, "rev-list", "--count", self.filing_ref("a")), "1")
        print("unchanged sync remote calls:", calls)
        self.file("a", rid, part="Beta", title="Better kiln decision", batch="new-file", at=T0)
        self.mem("a", "tidy-undo", "filed")
        self.sync("a")
        self.calls()
        offline = self.root / "offline"
        offline.touch()
        failed = self.sync("b")
        self.assertEqual((failed["status"], failed["exit_code"]), (normal["status"], normal["exit_code"]))
        self.assertEqual(failed["phases"]["remote-filing"], "failed")
        self.assertEqual(self.filed("b", rid), (["Alpha"], "Kiln decision"))
        offline.unlink()
        self.calls()
        self.sync("b")
        self.assertEqual([call for call in self.calls() if call.startswith("filing ")],
                         ["filing ls-remote", "filing fetch"])
        self.assertEqual(self.filed("b", rid), (["Beta"], "Better kiln decision"))

    def test_corrupt_and_future_snapshots_preserve_the_peer_then_deletion_removes_it(self):
        rid = self.pair()
        self.initialize("c")
        self.file("a", rid, part="Alpha", title="Kiln decision", at=T1)
        self.sync("a")
        self.sync("b")
        normal = self.sync("c")
        good = self.tip(self.filing_ref("a"))
        self.replace_snapshot("a", b"missing filing header\n")
        failed = self.sync("b")
        self.assertEqual((failed["status"], failed["exit_code"]), (normal["status"], normal["exit_code"]))
        self.assertEqual(failed["phases"]["remote-filing"], "failed")
        self.assertEqual(self.filed("b", rid), (["Alpha"], "Kiln decision"))
        future = self.replace_snapshot("a", b"hearting-memory-filing 2\nfuture rows\n")
        self.file("c", rid, part="Gamma", title="Fallback title", at=T2)
        self.sync("c")
        self.sync("b")
        self.assertEqual(self.filed("b", rid), (["Alpha"], "Kiln decision"))
        self.sync("a")
        self.assertEqual(self.tip(self.filing_ref("a")), future)
        git(self.remote, "update-ref", self.filing_ref("a"), good)
        self.sync("b")
        git(self.remote, "update-ref", "-d", self.filing_ref("a"))
        self.sync("b")
        self.assertEqual(self.filed("b", rid), (["Gamma"], "Fallback title"))
        self.initialize("d")
        self.sync("d")
        self.assertEqual(self.filed("d", rid), self.filed("b", rid))

    def test_snapshot_discards_bad_rows_and_checks_fingerprint_and_list(self):
        rid = self.pair()
        with self.connect("a") as con:
            basis = load_module("structure").record_basis(con, rid)

        def row(kind, value, record=rid, fingerprint=basis, project=PROJECT, batch="fixture"):
            return [kind, record, value, batch, project, "structure", fingerprint, T0]

        lines = [row("part", "Beta"), row("part", "No such part"), row("title", "Kiln decision"),
                 row("title", "password: synthetic-example-secret", batch="before"),
                 row("title", "\u202edirection", batch="before"),
                 row("part", "Alpha", fingerprint="0" * 64), row("part", "Gamma", project="other"),
                 row("part", "Gamma", record="record-not-here"),
                 row("title", "Wrong batch", batch="bad/batch"), row("part", "A" * 61), {"bad": "fields"}]
        blob = b"hearting-memory-filing 1\n" + b"".join(json.dumps(line).encode() + b"\n" for line in lines)
        self.replace_snapshot("a", blob + b"\xff\n" + b"[" * 1200 + b"\n")
        self.sync("b")
        self.assertEqual(self.filed("b", rid), (["Beta"], "Kiln decision"))
        for invalid in (b"hearting-memory-filing 1\n" + b"x" * (16 * 1024 * 1024),
                        b"hearting-memory-filing 1\n" + b"\n" * 50_001):
            self.replace_snapshot("a", invalid)
            self.assertEqual(self.sync("b")["phases"]["remote-filing"], "failed")
            self.assertEqual(self.filed("b", rid), (["Beta"], "Kiln decision"))


if __name__ == "__main__":
    unittest.main()
