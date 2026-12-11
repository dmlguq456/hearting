"""12-09: the obligation runner resolves the steward relations once per ledger generation.

Every steward-check duty of a runner pass asked ``_relations()``, and each call resolved every
seat ledger again, one ``_transition_rows`` call (and one state-root lookup) per seat key. This
pins the two reductions and that what they return is unchanged:

* ``resolved_steward_relations`` reads all seat keys in one ``_seat_keys_transition_rows`` call:
  the same rows in the same order as the per-key reads, and an empty key keeps its old
  whole-directory read;
* inside the runner's ``relation_pass`` ``_relations()`` resolves once per generation of the
  markers, handover snapshots and seat ledgers (the Fleet reader's stat key), again when one
  changes, and fresh outside a pass, in the next pass, for an empty answer or an unreadable key;
* a runner pass advances the same duties to the same rows with and without the pass.

Everything is synthetic in a private HOME; no real session, ledger or runner is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import copy
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]

import dispatch_seat_handover as handover  # noqa: E402
import peer_obligations  # noqa: E402
import session_tidy  # noqa: E402
import steward_check as SC  # noqa: E402
from fleet.collectors import steward  # noqa: E402

T0 = 1_000_000.0
TS = "2026-12-09T00:00:00Z"


def _load_peer_steward():
    spec = importlib.util.spec_from_file_location("peer_steward_relation_pass_1209",
                                                  ROOT / "utilities" / "peer-steward.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class World(unittest.TestCase):
    """Markers, seat ledgers and one same-seat handover, read for real in a private HOME."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="relation-pass-1209-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        for key in tuple(os.environ):
            if key.startswith(("AGENT_", "HERDR_", "OPENCODE_", "CLAUDE_", "CODEX_", "XDG_", "HARNESS_")):
                os.environ.pop(key, None)
        home = self.root / "home"
        home.mkdir()
        os.environ["HOME"] = str(home)
        os.environ["XDG_STATE_HOME"] = str(home / ".local" / "state")
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(self.root / "peer")
        (self.root / "jobs.log").touch()
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.root / "jobs.log")
        for cache in (handover._LINEAGE_GRAPH_CACHE, handover._TRANSITION_ROWS, SC._THROTTLE):
            cache.clear()
            self.addCleanup(cache.clear)
        steward._RELATIONS_OBSERVATION = None
        self.addCleanup(setattr, steward, "_RELATIONS_OBSERVATION", None)
        token = handover._TRUST_LEDGER_GENERATIONS.set(True)  # as the runner sets it
        self.addCleanup(handover._TRUST_LEDGER_GENERATIONS.reset, token)
        self.markers = self.root / "peer-steward"
        self.sessions = session_tidy.state_root() / "sessions"
        self.sessions.mkdir(parents=True)
        pm = SimpleNamespace(
            steward_marker_roots=lambda: ([self.root], "fixture"),
            read_steward_markers=self.read_markers,
            steward_evidence_targets=lambda value: list(value["targets"].values()))
        for patcher in (mock.patch.object(steward, "_peer_message_module", return_value=pm),
                        mock.patch.object(handover, "_peer_message", return_value=pm)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for index in range(6):
            self.write_ledger(f"seat-{index:03d}", [
                {"ts": 1, "harness": "claude", "sid": f"s-{index}", "event": "start"},
                {"ts": 2, "harness": "claude", "sid": f"s-{index}", "event": "prompt"}])
        a = self.marker("claude", "holder-a", "seat-a")
        self.marker("claude", "holder-b", "seat-b")
        self.marker("claude", "holder-c", "seat-c")
        self.marker("codex", "holder-l", None)  # legacy form: the resolver reads every ledger
        # holder-a handed its seat over to holder-a2; holder-b released its role.
        relation = handover._marker_relation("claude", "holder-a", a, list(a["targets"].values()))
        edge = {"from": "holder-a", "to": "holder-a2", "snapshot_id": "snap-1"}
        self.write_ledger("seat-a", [
            {"ts": 10, "harness": "claude", "sid": "holder-a", "event": "start"},
            {"ts": 20, "event": "handover", "seat_key": "seat-a", "harness": "claude",
             "from": "holder-a", "sid": "holder-a2", "snapshot_id": "snap-1", "source": "tidy-clear",
             "steward": {"roles": [{**relation, "holder": {"harness": "claude", "sid": "holder-a2"},
                                    "lineage": [edge]}]}}])
        self.write_ledger("seat-b", [
            {"ts": 10, "harness": "claude", "sid": "holder-b", "event": "start"},
            {"ts": 30, "event": "steward-release", "harness": "claude", "sid": "holder-b",
             "generation": "gen-holder-b", "seat_key": "seat-b"}])
        self.write_ledger("seat-c", [{"ts": 10, "harness": "claude", "sid": "holder-c", "event": "start"}])

    def marker(self, harness, sid, seat_key, generation=None):
        data = {"schema_version": 1, "harness": harness, "session_id": sid, "updated": TS,
                "generation": generation or f"gen-{sid}",
                "targets": {"self": {"source": "explicit", "kind": "explicit", "harness": "unknown",
                                     "name": "-", "ts": TS}}}
        if seat_key:
            data["seat_key"] = seat_key
        path = self.markers / harness / f"{sid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return data

    def read_markers(self, _roots):
        return {(path.parent.name, data["session_id"]): data
                for path in sorted(self.markers.glob("*/*.json"))
                for data in (json.loads(path.read_text()),)}

    def write_ledger(self, key, rows):
        (self.sessions / f"{key}.jsonl").write_text(
            "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))

    def append(self, key, row):
        with (self.sessions / f"{key}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")

    def holders(self, relations):
        return sorted((r["holder"]["sid"], r["released"]) for r in relations)

    def counted(self):
        return mock.patch.object(handover, "resolved_steward_relations",
                                 wraps=handover.resolved_steward_relations)


def _per_key_resolution(**options):
    """``resolved_steward_relations`` as it read before: one ``_transition_rows`` per key."""
    batched = handover._seat_keys_transition_rows

    def per_key(keys):
        keys = list(keys)
        if len(keys) == 1:
            return batched(keys)
        return [entry for key in keys for entry in handover._transition_rows(key)]
    with mock.patch.object(handover, "_seat_keys_transition_rows", per_key):
        return handover.resolved_steward_relations(**options)


class SeatRowsInOneRead(World):
    def test_the_fixture_resolves_a_handover_a_release_and_a_legacy_marker(self):
        self.assertEqual(self.holders(handover.resolved_steward_relations(include_released=True)), [
            ("holder-a2", False), ("holder-b", True), ("holder-c", False), ("holder-l", False)])

    def test_batched_rows_equal_the_per_key_reads_in_rows_and_order(self):
        keys = sorted(path.stem for path in self.sessions.glob("*.jsonl"))
        per_key = [entry for key in keys for entry in handover._transition_rows(key)]
        self.assertGreater(len(per_key), 1)
        self.assertEqual(handover._seat_keys_transition_rows(keys), per_key)
        with mock.patch.object(handover, "_role_states", wraps=handover._role_states) as states, \
                mock.patch.object(handover, "_transition_rows", wraps=handover._transition_rows) as single, \
                mock.patch.object(session_tidy, "state_root", wraps=session_tidy.state_root) as root:
            batched = handover.resolved_steward_relations(include_released=True)
        self.assertEqual(states.call_args.kwargs["rows"], per_key)
        self.assertEqual(single.call_count, 0)
        self.assertLess(root.call_count, len(keys))
        for include_released in (True, False):
            self.assertEqual(handover.resolved_steward_relations(include_released=include_released),
                             _per_key_resolution(include_released=include_released))
        self.assertEqual(batched, _per_key_resolution(include_released=True))

    def test_an_empty_seat_key_keeps_its_whole_directory_read(self):
        (self.markers / "codex" / "holder-l.json").unlink()  # only seat-named markers now
        with mock.patch.object(handover, "_snapshot_seat_keys", return_value={"", "seat-c"}), \
                mock.patch.object(handover, "_role_states", wraps=handover._role_states) as states, \
                mock.patch.object(handover, "_transition_rows", wraps=handover._transition_rows) as single:
            relations = handover.resolved_steward_relations(include_released=True)
            old = _per_key_resolution(include_released=True)
        keys = sorted({"", "seat-a", "seat-b", "seat-c"})
        self.assertEqual(states.call_args_list[0].kwargs["rows"],
                         [entry for key in keys for entry in handover._transition_rows(key)])
        self.assertIn(mock.call(""), single.call_args_list)
        self.assertEqual(relations, old)


class RelationsOncePerGeneration(World):
    def test_outside_a_runner_pass_every_call_resolves(self):
        with self.counted() as read:
            SC._relations()
            SC._relations()
        self.assertEqual(read.call_count, 2)

    def test_a_pass_resolves_once_while_the_generation_holds(self):
        fresh = copy.deepcopy(handover.resolved_steward_relations(include_released=False))
        with self.counted() as read, SC.relation_pass():
            self.assertEqual(SC._relations(), fresh)
            kept = SC._relations()
            self.assertEqual(kept, fresh)
            kept[0]["holder"]["sid"] = "caller mutation"  # a caller cannot change the pass's copy
            self.assertEqual(SC._relations(), fresh)
            self.assertEqual(SC._role_held("claude", "holder-a"),
                             {"held": False, "reason": "holder-changed",
                              "successor": ("claude", "holder-a2")})
            self.assertEqual(SC._holder_seat_keys("claude", "holder-c"), {"seat-c"})
        self.assertEqual(read.call_count, 1)

    def test_a_changed_generation_resolves_again(self):
        with self.counted() as read, SC.relation_pass():
            self.assertTrue(SC._role_held("claude", "holder-c")["held"])
            # A release appended to a seat ledger meanwhile is seen in the same pass.
            self.append("seat-c", {"ts": 40, "event": "steward-release", "harness": "claude",
                                   "sid": "holder-c", "generation": "gen-holder-c", "seat_key": "seat-c"})
            self.assertEqual(SC._role_held("claude", "holder-c")["reason"], "role-released")
            self.assertEqual(read.call_count, 2)
            # So is a new marker, and an unrelated ledger's append is a change as well.
            self.marker("claude", "holder-d", "seat-d")
            self.assertTrue(SC._role_held("claude", "holder-d")["held"])
            self.assertEqual(read.call_count, 3)
            self.append("seat-001", {"ts": 9, "harness": "claude", "sid": "s-1", "event": "prompt"})
            SC._relations()
            self.assertEqual(read.call_count, 4)
            self.assertEqual(SC._relations(), handover.resolved_steward_relations(include_released=False))
            self.assertEqual(read.call_count, 5)  # the comparison's own fresh read
            SC._relations()
            self.assertEqual(read.call_count, 5)

    def test_the_next_pass_resolves_again(self):
        with self.counted() as read:
            with SC.relation_pass():
                SC._relations()
                SC._relations()
            with SC.relation_pass():
                SC._relations()
            SC._relations()
        self.assertEqual(read.call_count, 3)

    def test_an_empty_answer_is_not_kept(self):
        for path in self.markers.glob("*/*.json"):
            path.unlink()
        with self.counted() as read, SC.relation_pass():
            self.assertEqual(SC._relations(), [])
            self.assertEqual(SC._relations(), [])
        self.assertEqual(read.call_count, 2)

    def test_an_unreadable_generation_resolves_every_call(self):
        with self.counted() as read, SC.relation_pass(), \
                mock.patch.object(steward, "_relations_generation", side_effect=OSError("gone")):
            self.assertEqual(SC._relations(), SC._relations())
        self.assertEqual(read.call_count, 2)


class RunnerPassRows(World):
    """The real runner reconcile advances the same duties to the same rows with the pass."""

    @classmethod
    def setUpClass(cls):
        cls.peer_steward = _load_peer_steward()

    def setUp(self):
        super().setUp()
        golden = self.root / "golden"
        store = peer_obligations.ObligationStore(golden)
        for harness, sid in (("claude", "holder-a"), ("claude", "holder-a2"),
                             ("claude", "holder-b"), ("claude", "holder-c")):
            record = SC.register(harness, sid, now=T0, store=store, ensure_runner=False)
            self.assertIsNotNone(record)
            store.update(record["id"], observation={
                **record["observation"], "phase": "notified", "notice_delivery_id": f"d-{sid}"})
        self.golden = golden
        for name, replacement in (
                ("_now", lambda: T0 + 60), ("_end_observation", lambda: None),
                ("_session_liveness", lambda *_a, **_k: "live"),
                ("_notice_record", lambda *_a: {"state": "pending"}),
                ("_retire_notice", lambda *_a, **_k: True)):
            patcher = mock.patch.object(SC, name, side_effect=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def runner_pass(self, name, scope):
        SC._THROTTLE.clear()
        root = self.root / name
        shutil.copytree(self.golden, root)
        store = peer_obligations.ObligationStore(root)
        duties = self.peer_steward._runner_duties(store)
        with mock.patch.object(store, "update", wraps=store.update) as update, self.counted() as read:
            with scope():
                self.peer_steward._reconcile_obligations(store, duties)
        records = {duty["id"]: {key: copy.deepcopy(value) for key, value in store.get(duty["id"]).items()
                                if key in {"state", "cleanup", "observation"}}
                   for duty in duties}
        return [(call.args, call.kwargs) for call in update.call_args_list], records, read.call_count

    def test_same_rows_and_order_with_fewer_resolutions(self):
        import contextlib
        rows, records, plain = self.runner_pass("plain", contextlib.nullcontext)
        pass_rows, pass_records, once = self.runner_pass("pass", self.peer_steward._steward_relation_pass)
        self.assertEqual(pass_rows, rows)
        self.assertEqual(pass_records, records)
        reasons = sorted((record["observation"] or {}).get("reason") for record in records.values()
                         if record["state"] == "complete")
        self.assertEqual(reasons, ["holder-changed", "role-released"])
        self.assertGreaterEqual(plain, 8)
        self.assertEqual(once, 1)

    def test_runner_pass_without_the_steward_check_module_still_runs(self):
        with mock.patch.object(self.peer_steward, "_steward_check_module", side_effect=ImportError("gone")):
            scope = self.peer_steward._steward_relation_pass()
        with scope:
            pass


if __name__ == "__main__":
    unittest.main()
