#!/usr/bin/env python3
"""Why a harness was chosen: the choice is unchanged, and each reason is a fact that decided it.

Three things are checked here.

1. The allocation is the same as before reasons existed: the shared selector, the
   recent-attempt ranking, the stage order and the batch placement are run over one
   input matrix and compared with the table the pre-change code produced
   (`fixtures/allocation-reason-baseline.json`, written by `--emit <root>` from the
   pre-change checkout named in it).
2. Each reason code appears for an input where that one fact decides, and changing only
   that fact changes the harness. A path that names no reason shows "automatic allocation".
3. The reason reaches the `[경로]` card line, the owner and stage receipts, the allocation
   ledger and its readers, and the `dispatch-defaults allocation` preview, in both languages.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import base64
import contextlib
import importlib.util
import io
import itertools
import json
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "utilities" / "fixtures" / "allocation-reason-baseline.json"
HARNESSES = ("claude", "codex", "opencode")
LETTER = {"claude": "c", "codex": "x", "opencode": "o", None: "-"}
BAND = {"primary": "p", "relief": "r", "last_resort": "l", None: "-"}


def load(root, filename, name):
    """A fresh copy of `root/utilities/<filename>` (its siblings import from `root` too)."""
    utilities = str(Path(root) / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    spec = importlib.util.spec_from_file_location(name, Path(root) / "utilities" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# The input matrix (strategies, candidates, usage left, limits, recent counts,
# tiers, fields, a named harness, light work) and what each path picks from it
# ---------------------------------------------------------------------------

POLICIES = {
    "two": {"primary": ["claude", "codex"], "relief": [], "last_resort": [], "promote_relief_below": 0},
    "three": {"primary": ["claude", "codex", "opencode"], "relief": [], "last_resort": [], "promote_relief_below": 0},
    "tail": {"primary": ["claude", "codex"], "relief": [], "last_resort": ["opencode"], "promote_relief_below": 0},
    "relief": {"primary": ["claude"], "relief": ["codex"], "last_resort": [], "promote_relief_below": 30},
    "wide": {"primary": ["codex"], "relief": ["claude"], "last_resort": ["opencode"], "promote_relief_below": 50},
}


def score_sets(capacity, now=1_000_000.0):
    week = 7 * 24 * 3600.0
    soon = capacity._headroom([(55.0, now + 2 * 3600, week)], now)      # 45 left, resets in 2h
    late = capacity._headroom([(55.0, now + 150 * 3600, week)], now)    # 45 left, resets in 150h
    return {
        "even": {"claude": 60.0, "codex": 60.0, "opencode": 60.0},
        "spread": {"claude": 90.0, "codex": 40.0, "opencode": 20.0},
        "low-claude": {"claude": 10.0, "codex": 60.0, "opencode": 80.0},
        "all-low": {"claude": 12.0, "codex": 8.0, "opencode": 5.0},
        "unknown": {"claude": None, "codex": 60.0, "opencode": None},
        "low-pair": {"claude": 25.0, "codex": 25.0, "opencode": None},
        "reset": {"claude": soon, "codex": late, "opencode": 45.0},
        "edge": {"claude": 0.0, "codex": 50.0, "opencode": 100.0},
        "gate-edge": {"claude": 14.0, "codex": 16.0, "opencode": 30.0},
    }


COUNTS = {"none": {"claude": 0, "codex": 0, "opencode": 0},
          "claude-busy": {"claude": 3, "codex": 1, "opencode": 0},
          "codex-busy": {"claude": 0, "codex": 5, "opencode": 2}}
EXTRAS = {
    "plain": {},
    "user": {"preferred": "claude", "affinity_weight": 0.85, "headroom_exponent": 2,
             "harness_weights": {"codex": 0.5, "opencode": 0.2}},
    "field": {"preferred": "codex", "affinity_weight": 0.65, "headroom_exponent": 1,
              "harness_weights": {"claude": 0.95, "codex": 0.85, "opencode": 1.0}},
    "owner-order": {"preferred": "claude", "affinity_weight": 0.85, "headroom_exponent": 2,
                    "harness_weights": {"codex": 0.5}, "preference_order": ["codex", "claude", "opencode"]},
}
STATES = {"ok": dict.fromkeys(HARNESSES, "ok"),
          "codex-limited": {"claude": "ok", "codex": "limited(test)", "opencode": "ok"}}


def _short(name, band, flat, promote):
    return f"{LETTER[name]}|{BAND[band]}|{''.join(LETTER[n] for _b, n in flat)}|{int(bool(promote))}"


def run_select(capacity):
    """Every select case as one short row: pick, band, gate-first order, relief promoted."""
    rows = []
    for strategy, (policy_name, policy), (score_name, scores), (count_name, counts), gate, \
            (extra_name, extra), (state_name, states) in itertools.product(
                ("balanced", "capacity-aware"), POLICIES.items(), score_sets(capacity).items(),
                COUNTS.items(), (85, 90), EXTRAS.items(), STATES.items()):
        name, band, ranks, promote = capacity.select(
            policy, states, counts, list(HARNESSES), scores, strategy=strategy, usage_gate_used_percent=gate,
            **extra)
        order = ("relief", "primary", "last_resort") if promote else ("primary", "relief", "last_resort")
        flat = capacity.ordered_candidates(ranks, order, scores, strategy=strategy, usage_gate_used_percent=gate)
        rows.append(_short(name, band, flat, promote))
    return rows


def run_rank(allocation):
    rows = []
    for candidates in (("claude",), ("claude", "codex"), ("codex", "claude", "opencode"), ("opencode", "codex")):
        for counts in COUNTS.values():
            for declared in (HARNESSES, ("codex", "opencode", "claude"), ("opencode",)):
                rows.append("".join(LETTER[n] for n in allocation.rank_harnesses(
                    candidates, counts, declared_order=declared)))
    return rows


def _stage_route(allocation, *, pin=None):
    route = {"route_id": "rt-reason-matrix", "route_hash": "sha256:matrix", "dispatch_allocation": allocation}
    if pin:
        route["selection_pins"] = {"contract_version": 1, "worker": {"harness": pin, "model": None, "effort": None}}
    return route


def _stage_node(policy, *, kind="stage-worker", affinity=None, profile="balanced-deep"):
    candidates = [{"child_harness": h, "status": "supported"} for h in HARNESSES]
    node = {"id": "stage", "kind": kind, "dispatch_depth": 2, "model_profile": profile, "harness_policy": policy,
            "fallback_hops": [{"fallback_hop": "same-harness-headless", "ordinal": 1, "candidates": candidates}]}
    if affinity:
        node["harness_affinity"] = affinity
    return node


def _stage_allocations():
    base = {"strategy": "balanced", "window": 30, "usage_gate_used_percent": 85, "harness_order": list(HARNESSES)}
    return {
        "balanced": base,
        "balanced-user": {**base, "depth_affinity": {"owner": "claude", "worker": "codex"},
                          "depth_affinity_weight": 0.85, "usage_headroom_exponent": 2,
                          "harness_weights": {"codex": 0.5, "opencode": 0.2}, "split_light_history": True},
        "capacity-aware": {**base, "strategy": "capacity-aware", "depth_affinity": {"worker": "codex"},
                           "depth_affinity_weight": 0.65},
        "least-recent": {**base, "strategy": "least-recent-attempts"},
    }


@contextlib.contextmanager
def stage_patches(stage, scores, counts, states, enabled=HARNESSES, review_model=None):
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(stage.DISPATCH_NODE, "current_launch_defaults",
                                              return_value={"schema_version": 4}))
        stack.enter_context(mock.patch.object(stage.DISPATCH_NODE.ROUTE.DEFAULTS, "current_enabled_harnesses",
                                              return_value=list(enabled)))
        stack.enter_context(mock.patch.object(stage, "_usage_states", return_value=dict(states)))
        stack.enter_context(mock.patch.object(stage, "attempt_counts", return_value=dict(counts)))
        stack.enter_context(mock.patch.object(stage.CAPACITY, "capacity_report",
                                              return_value={"scores": dict(scores), "sources": {}}))
        stack.enter_context(mock.patch.object(stage, "_review_model_choice", return_value=review_model))
        yield


def run_stage(stage, capacity):
    rows = []
    scores = score_sets(capacity)
    for (alloc_name, allocation), policy_name, kind, affinity, score_name, (count_name, counts), \
            (state_name, states), pin in itertools.product(
                _stage_allocations().items(), ("two", "tail", "relief"), ("stage-worker", "review-worker"),
                (None, "codex"), ("even", "spread", "low-claude", "all-low", "unknown"),
                list(COUNTS.items())[:2], STATES.items(), (None, "opencode")):
        node = _stage_node(POLICIES[policy_name], kind=kind, affinity=affinity)
        with stage_patches(stage, scores[score_name], counts, states):
            ordered, _context = stage.ordered_fallback_hops(_stage_route(allocation, pin=pin), node, Path(os.devnull))
        rows.append("".join(LETTER.get(hop["candidates"][0].get("child_harness"), "?") for hop in ordered))
    return rows


def _batch_route(allocation, *, review=False, pin=None, policy=None, second_policy=None):
    nodes = []
    for index, node_id in enumerate(("plan", "plan-alt")):
        nodes.append({
            "id": node_id, "kind": "review-worker" if review else "plan-worker", "dispatch_depth": 2,
            "depends_on": ["frame"], "parallel_group": "plan", "replica_group": "plan",
            "parallel_leg_index": index, "parallel_leg_count": 2,
            "model_profile": "balanced-deep" if index == 0 else "light",
            "perspective": f"p{index}", "harness_affinity": "codex" if (index == 1 and pin == "affinity") else "unspecified",
            "harness_policy": dict((second_policy if index == 1 and second_policy else policy) or POLICIES["three"]),
            "fallback_hops": [{"fallback_hop": "same-harness-headless", "ordinal": 1,
                               "candidates": [{"child_harness": h, "status": "supported"} for h in HARNESSES]}],
        })
    route = {"route_id": "rt-batch-matrix", "route_hash": "sha256:batch", "nodes": nodes,
             "dispatch_allocation": allocation}
    if pin in HARNESSES:
        route["selection_pins"] = {"contract_version": 1, "worker": {"harness": pin, "model": None, "effort": None}}
    return route


@contextlib.contextmanager
def batch_patches(batch, scores, counts, limited=(), enabled=HARNESSES):
    def resolve(route, node, adapter, parent_identity=None):
        if adapter not in HARNESSES:
            raise batch.DISPATCH_NODE.DispatchNodeError("dispatch-evidence-no-eligible-fallback", adapter=adapter)
        return batch.DISPATCH_NODE.CheckedSelection({"status": "supported", "child_harness": adapter},
                                                    {"child_harness": adapter, "status": "supported"},
                                                    "same-harness-headless", 1 + HARNESSES.index(adapter))
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(batch.DISPATCH_NODE, "current_launch_defaults",
                                              return_value={"schema_version": 4}))
        stack.enter_context(mock.patch.object(batch.ROUTE_MODULE.DEFAULTS, "current_enabled_harnesses",
                                              return_value=list(enabled)))
        stack.enter_context(mock.patch.object(batch.DISPATCH_NODE, "resolve_checked_tuple", side_effect=resolve))
        stack.enter_context(mock.patch.object(batch.CAPACITY, "capacity_scores", return_value=dict(scores)))
        stack.enter_context(mock.patch.object(batch, "attempt_counts_for_profiles",
                                              side_effect=lambda jobs, allocation, profiles: {
                                                  profile: dict(counts) for profile in profiles}))
        stack.enter_context(mock.patch("dispatch_capacity_evidence.active_limits", return_value={
            harness: {"reset_epoch": 4102444800} for harness in limited}))
        yield


def run_batch(batch, capacity):
    rows = []
    scores = score_sets(capacity)
    for (alloc_name, allocation), review, pin, score_name, (count_name, counts), limited, policy_name in \
            itertools.product(_stage_allocations().items(), (False, True), (None, "codex", "affinity"),
                              ("even", "spread", "low-claude", "all-low", "unknown"), list(COUNTS.items())[:2],
                              ((), ("codex",)), ("three", "tail")):
        route = _batch_route(allocation, review=review, pin=pin, policy=POLICIES[policy_name])
        with batch_patches(batch, {k: v for k, v in scores[score_name].items()}, counts, limited):
            try:
                placed, _independence, _diagnostics = batch.assign_harnesses(
                    route, route["nodes"], allow_degraded=True, jobs=Path(os.devnull))
                rows.append("".join(LETTER[adapter] for _node, adapter, _hop, _ordinal in placed))
            except batch.BatchError as exc:
                rows.append("!" + exc.reason)
    return rows


def matrix(root):
    """Every path's choices over the matrix, from the code under `root`."""
    capacity = load(root, "harness-capacity.py", f"reason_matrix_capacity_{abs(hash(str(root)))}")
    allocation = load(root, "dispatch_allocation.py", f"reason_matrix_allocation_{abs(hash(str(root)))}")
    stage = load(root, "stage-dispatch-fallback.py", f"reason_matrix_stage_{abs(hash(str(root)))}")
    batch = load(root, "dispatch-batch.py", f"reason_matrix_batch_{abs(hash(str(root)))}")
    with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": ""}):
        return {"select": run_select(capacity), "rank": run_rank(allocation),
                "stage": run_stage(stage, stage.CAPACITY), "batch": run_batch(batch, batch.CAPACITY)}


def pack(rows):
    return base64.b64encode(zlib.compress("\n".join(rows).encode(), 9)).decode()


def unpack(text):
    return zlib.decompress(base64.b64decode(text)).decode().split("\n")


def emit(root):
    """`--emit <root>`: the fixture for the code under `root` (run it from the pre-change checkout)."""
    tables = matrix(root)
    commit = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], text=True,
                            capture_output=True).stdout.strip() or "-"
    return {"schema": 1, "source": str(commit),
            "note": "Choices of the pre-change selectors over allocation_reason.test.py's matrix "
                    "(pick|band|order|promoted for select; order for rank/stage; leg harnesses for batch).",
            "counts": {name: len(rows) for name, rows in tables.items()},
            "tables": {name: pack(rows) for name, rows in tables.items()}}


# ---------------------------------------------------------------------------
# 1. The allocation is unchanged
# ---------------------------------------------------------------------------

class AllocationUnchangedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"FLEET_USAGE_STATE_DIR": str(Path(tmp.name) / "usage"),
                                           "AGENT_DISPATCH_JOBS": str(Path(tmp.name) / "jobs.log")})
        env.start()
        self.addCleanup(env.stop)

    def test_every_path_chooses_as_the_pre_change_code_did(self):
        expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
        actual = matrix(ROOT)
        for name, packed in expected["tables"].items():
            with self.subTest(path=name):
                before = unpack(packed)
                self.assertEqual(len(actual[name]), len(before))
                changed = [(index, old, new) for index, (old, new) in enumerate(zip(before, actual[name]))
                           if old != new]
                self.assertEqual(changed[:10], [], f"{len(changed)} {name} cases differ from {expected['source']}")


# ---------------------------------------------------------------------------
# 2. Each reason is a fact that decided the choice
# ---------------------------------------------------------------------------

CAP = load(ROOT, "harness-capacity.py", "reason_capacity")
DA = load(ROOT, "dispatch_allocation.py", "reason_allocation")
TWO = POLICIES["two"]
EVEN = {"claude": 0, "codex": 0, "opencode": 0}
OK = dict.fromkeys(HARNESSES, "ok")


def choose(scores, *, policy=TWO, counts=EVEN, states=OK, strategy="balanced", gate=85, order=HARNESSES, **extra):
    return CAP.choose(policy, states, counts, list(order), scores, strategy=strategy,
                      usage_gate_used_percent=gate, **extra)


class ReasonIsTheDecidingFactTest(unittest.TestCase):
    """For each code: an input that yields it, and the same input with only that fact changed
    picks another harness."""

    def assertReason(self, choice, name, codes):
        self.assertEqual(choice.name, name, choice.reason)
        self.assertEqual(choice.reason["codes"], codes, choice.reason)
        self.assertEqual(choice.reason["facts"]["chosen"], name)

    def flips(self, before, after):
        self.assertNotEqual(before.name, after.name, (before.reason, after.reason))

    def test_select_returns_the_same_four_values_as_choose(self):
        scores = {"claude": 60.0, "codex": 40.0, "opencode": 10.0}
        choice = choose(scores, policy=POLICIES["tail"], counts={"claude": 3, "codex": 1, "opencode": 0})
        self.assertEqual(CAP.select(POLICIES["tail"], OK, {"claude": 3, "codex": 1, "opencode": 0}, list(HARNESSES),
                                    scores, strategy="balanced", usage_gate_used_percent=85), tuple(choice[:4]))

    def test_only_one(self):
        limited = {**OK, "codex": "limited(test)"}
        scores = {"claude": 40.0, "codex": 80.0}
        self.assertReason(choose(scores, states=limited), "claude", ["only-one"])
        self.assertEqual(choose(scores, states=limited).reason["facts"]["excluded"], {"codex": "limited(test)"})
        self.flips(choose(scores, states=limited), choose(scores))

    def test_a_gated_harness_that_would_lose_anyway_is_not_the_reason(self):
        # codex leads on usage with or without the gate: usage is what decided
        far = choose({"claude": 10.0, "codex": 60.0})
        self.assertReason(far, "codex", ["more-usage-left"])
        self.flips(far, choose({"claude": 60.0, "codex": 10.0}))

    def test_others_near_limit(self):
        # claude would win on recent attempts once it is outside the gate
        counts = {"claude": 0, "codex": 9}
        near = choose({"claude": 10.0, "codex": 60.0}, counts=counts)
        self.assertReason(near, "codex", ["others-near-limit"])
        self.assertEqual(near.reason["facts"]["against"], "claude")
        self.flips(near, choose({"claude": 20.0, "codex": 60.0}, counts=counts))

    def test_others_near_limit_when_the_gate_passes_the_harness_this_tier_uses_first(self):
        first = {**POLICIES["relief"], "promote_relief_below": 0}   # claude first, codex after it
        near = choose({"claude": 10.0, "codex": 60.0}, policy=first)
        self.assertReason(near, "codex", ["others-near-limit"])
        self.flips(near, choose({"claude": 20.0, "codex": 60.0}, policy=first))

    def test_all_near_limit_takes_the_most_usage_left(self):
        low = choose({"claude": 12.0, "codex": 8.0})
        self.assertReason(low, "claude", ["all-near-limit", "more-usage-left"])
        self.flips(low, choose({"claude": 12.0, "codex": 14.0}))

    def test_more_usage_left(self):
        more = choose({"claude": 80.0, "codex": 40.0})
        self.assertReason(more, "claude", ["more-usage-left"])
        self.flips(more, choose({"claude": 40.0, "codex": 80.0}))
        capacity_aware = choose({"claude": 80.0, "codex": 40.0}, strategy="capacity-aware")
        self.assertReason(capacity_aware, "claude", ["more-usage-left"])
        self.flips(capacity_aware, choose({"claude": 40.0, "codex": 80.0}, strategy="capacity-aware"))

    def test_resets_soon(self):
        now = 1_000_000.0
        soon = CAP.windows_score([(55.0, now + 2 * 3600, 7 * 24 * 3600.0)], now)   # 45 left, resets in 2h
        resetting = choose({"claude": soon, "codex": 50.0})
        self.assertReason(resetting, "claude", ["resets-soon"])
        self.assertEqual(resetting.reason["facts"]["usage"], {"claude": 45.0, "codex": 50.0})
        self.flips(resetting, choose({"claude": 45.0, "codex": 50.0}))   # the same gauge without its reset time

    def test_other_resets_later(self):
        now = 1_000_000.0
        late = CAP.windows_score([(45.0, now + 150 * 3600, 7 * 24 * 3600.0)], now)  # 55 left, resets in 150h
        saved = choose({"claude": 50.0, "codex": late})
        self.assertReason(saved, "claude", ["other-resets-later"])
        self.flips(saved, choose({"claude": 50.0, "codex": 55.0}))

    def test_usage_unknown_counts_as_half(self):
        unknown = choose({"claude": None, "codex": 30.0})
        self.assertReason(unknown, "claude", ["usage-unknown"])
        self.flips(unknown, choose({"claude": 20.0, "codex": 30.0}))

    def test_set_share(self):
        weighted = choose({"claude": 60.0, "codex": 60.0}, harness_weights={"codex": 0.5})
        self.assertReason(weighted, "claude", ["set-share"])
        self.flips(weighted, choose({"claude": 60.0, "codex": 60.0}, harness_weights={"claude": 0.5}))
        preferred = choose({"claude": 60.0, "codex": 60.0}, preferred="codex", affinity_weight=0.85)
        self.assertReason(preferred, "codex", ["set-share"])
        self.flips(preferred, choose({"claude": 60.0, "codex": 60.0}, preferred="claude", affinity_weight=0.85))

    def test_fewer_recent(self):
        recent = choose({"claude": 60.0, "codex": 60.0}, counts={"claude": 3, "codex": 1})
        self.assertReason(recent, "codex", ["fewer-recent"])
        self.flips(recent, choose({"claude": 60.0, "codex": 60.0}, counts={"claude": 1, "codex": 3}))

    def test_two_facts_together(self):
        both = choose({"claude": 80.0, "codex": 40.0}, counts={"claude": 0, "codex": 2})
        self.assertReason(both, "claude", ["more-usage-left", "fewer-recent"])
        self.flips(both, choose({"claude": 40.0, "codex": 80.0}, counts={"claude": 2, "codex": 0}))

    def test_tie_order(self):
        tie = choose({"claude": 60.0, "codex": 60.0})
        self.assertReason(tie, "claude", ["tie-order"])
        self.flips(tie, choose({"claude": 60.0, "codex": 60.0}, order=("codex", "claude", "opencode")))

    def test_first_in_order(self):
        policy = {"primary": ["claude"], "relief": [], "last_resort": ["opencode"], "promote_relief_below": 0}
        first = choose({"claude": 40.0, "opencode": 90.0}, policy=policy)
        self.assertReason(first, "claude", ["first-in-order"])
        self.flips(first, choose({"claude": 40.0, "opencode": 90.0}, policy={**policy, "primary": ["claude", "opencode"],
                                                                              "last_resort": []}))

    def test_first_choice_low(self):
        low = choose({"claude": 20.0, "codex": 60.0}, policy=POLICIES["relief"])
        self.assertReason(low, "codex", ["first-choice-low"])
        self.flips(low, choose({"claude": 40.0, "codex": 60.0}, policy=POLICIES["relief"]))

    def test_owner_order(self):
        ordered = choose({"claude": 60.0, "codex": 60.0}, preference_order=["codex", "claude"])
        self.assertReason(ordered, "codex", ["owner-order"])
        self.flips(ordered, choose({"claude": 60.0, "codex": 60.0}, preference_order=["claude", "codex"]))

    def test_kind_preference(self):
        hoisted = choose({"claude": 80.0, "codex": 60.0}, strategy="capacity-aware", preferred="codex",
                         affinity_weight=0.65)
        self.assertReason(hoisted, "codex", ["kind-preference"])
        self.flips(hoisted, choose({"claude": 80.0, "codex": 40.0}, strategy="capacity-aware", preferred="codex",
                                   affinity_weight=0.65))

    def test_env_bias(self):
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": "codex"}):
            biased = choose({"claude": 80.0, "codex": 60.0})
        self.assertReason(biased, "codex", ["env-bias"])
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": ""}):
            self.flips(biased, choose({"claude": 80.0, "codex": 60.0}))

    def test_light_work(self):
        import work_intent as WI
        allocation = {"strategy": "balanced", "window": 30, "usage_gate_used_percent": 85,
                      "harness_order": list(HARNESSES), "harness_weights": {"codex": 0.2},
                      "split_light_history": True}
        route = {"dispatch_allocation": allocation}
        scores = {"claude": 60.0, "codex": 60.0, "opencode": None}
        light, _order = WI.automatic_choice(route, TWO, 2, scores, enabled=HARNESSES, profile="light",
                                             counts={"claude": 3, "codex": 1})
        self.assertReason(light, "codex", ["light-even", "fewer-recent"])
        self.flips(light, WI.automatic_choice(route, TWO, 2, scores, enabled=HARNESSES, profile="light",
                                               counts={"claude": 1, "codex": 3})[0])
        # the same facts outside light work keep the set shares, which then decide
        deep, _order = WI.automatic_choice(route, TWO, 2, scores, enabled=HARNESSES, profile="deep",
                                            counts={"claude": 3, "codex": 1})
        self.assertReason(deep, "claude", ["set-share"])

    def test_least_recent_attempts_ranking(self):
        ranked, reason = DA.rank_harnesses_with_reason(["claude", "codex"], {"claude": 2, "codex": 0})
        self.assertEqual((ranked[0], reason["codes"]), ("codex", ["fewer-recent"]))
        ranked, reason = DA.rank_harnesses_with_reason(["claude", "codex"], {})
        self.assertEqual((ranked[0], reason["codes"]), ("claude", ["tie-order"]))
        self.assertEqual(DA.rank_harnesses_with_reason(["codex"], {})[1]["codes"], ["only-one"])

    def test_nothing_chosen_has_no_reason(self):
        self.assertIsNone(choose({"claude": 60.0, "codex": 60.0}, states=dict.fromkeys(HARNESSES, "limited(x)")).reason)


class StagePathReasonTest(unittest.TestCase):
    """A step after the shared selection that moves the head names itself."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"FLEET_USAGE_STATE_DIR": str(Path(tmp.name) / "usage"),
                                           "AGENT_DISPATCH_JOBS": str(Path(tmp.name) / "jobs.log"),
                                           "HARNESS_CAPACITY_BIAS": ""})
        env.start()
        self.addCleanup(env.stop)
        self.stage = load(ROOT, "stage-dispatch-fallback.py", "reason_stage")
        self.allocation = _stage_allocations()["balanced"]

    def order(self, *, node=None, scores=None, counts=EVEN, states=OK, pin=None, **kwargs):
        node = node or _stage_node(TWO)
        with stage_patches(self.stage, scores or {"claude": 80.0, "codex": 40.0, "opencode": None}, counts, states):
            ordered, context = self.stage.ordered_fallback_hops(_stage_route(self.allocation, pin=pin), node,
                                                                Path(os.devnull), **kwargs)
        return [hop["candidates"][0]["child_harness"] for hop in ordered], context

    def test_the_selection_reason_reaches_the_stage_context(self):
        rank, context = self.order()
        self.assertEqual((rank[0], context["reason"]["codes"]), ("claude", ["more-usage-left"]))

    def test_a_person_named_harness(self):
        rank, context = self.order(pin="codex")
        self.assertEqual((rank[0], context["reason"]["codes"]), ("codex", ["named"]))
        self.assertEqual(context["reason"]["facts"]["before"], ["more-usage-left"])
        self.assertEqual(self.order()[0][0], "claude")

    def test_the_stage_set_harness(self):
        rank, context = self.order(node=_stage_node(TWO, affinity="codex"))
        self.assertEqual((rank[0], context["reason"]["codes"]), ("codex", ["stage-affinity"]))
        self.assertEqual(self.order(node=_stage_node(TWO))[0][0], "claude")

    def test_the_closure_check_returns_to_the_blocking_reviewer(self):
        rank, context = self.order(closure_harness="codex")
        self.assertEqual((rank[0], context["reason"]["codes"]), ("codex", ["closure-reviewer"]))

    def test_checks_that_need_no_sandbox(self):
        with mock.patch.object(self.stage, "unsandboxed_harness", side_effect=lambda h: h == "codex"):
            rank, context = self.order(handed_over=1)
        self.assertEqual((rank[0], context["reason"]["codes"]), ("codex", ["unsandboxed-checks"]))

    def test_a_review_on_another_model(self):
        rotated = {"status": "rotated", "harness": "codex", "profile": "deep", "model": "m",
                   "sealed_profile": "deep", "producer_models": ["p"]}
        node = _stage_node(TWO, kind="review-worker")
        with stage_patches(self.stage, {"claude": 80.0, "codex": 40.0}, EVEN, OK, review_model=rotated):
            ordered, context = self.stage.ordered_fallback_hops(_stage_route(self.allocation), node,
                                                                Path(os.devnull))
        self.assertEqual((ordered[0]["candidates"][0]["child_harness"], context["reason"]["codes"]),
                         ("codex", ["review-other-model"]))

    def test_a_quality_peer_keeps_the_review_tier(self):
        node = {**_stage_node(POLICIES["three"], kind="review-worker"), "model_profile": "deep"}
        parent = {"parent_harness": "claude", "parent_transport": "headless", "parent_sandbox": "workspace-write"}
        for row in node["fallback_hops"][0]["candidates"]:
            row.update(parent)
        scores = {"claude": 20.0, "codex": 20.0, "opencode": 90.0}
        with mock.patch.object(self.stage, "quality_peer_families", return_value={"claude", "codex"}):
            with stage_patches(self.stage, scores, EVEN, OK):
                ordered, context = self.stage.ordered_fallback_hops(
                    _stage_route(self.allocation), node, Path(os.devnull),
                    parent_identity=parent)
        self.assertEqual(ordered[0]["candidates"][0]["child_harness"], "claude")
        self.assertEqual(context["reason"]["codes"], ["quality-peer"])
        self.assertEqual(context["reason"]["facts"]["before"], ["more-usage-left"])

    def test_a_later_hop_that_started_says_so(self):
        _rank, context = self.order()
        launched = self.stage._recompute_verdicts_for_child(context, "codex")
        self.assertEqual(launched["reason"]["codes"], ["next-after-start-failure"])
        self.assertEqual(launched["reason"]["facts"]["planned"], "claude")
        self.assertEqual(self.stage._recompute_verdicts_for_child(context, "claude")["reason"], context["reason"])

    def test_the_stage_receipt_line(self):
        _rank, context = self.order()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.stage.emit_allocation(context)
        self.assertIn("allocation_reason=more-usage-left\nallocation_reason_against=codex\n", out.getvalue())


class BatchPathReasonTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"FLEET_USAGE_STATE_DIR": str(Path(tmp.name) / "usage"),
                                           "AGENT_DISPATCH_JOBS": str(Path(tmp.name) / "jobs.log"),
                                           "HARNESS_CAPACITY_BIAS": ""})
        env.start()
        self.addCleanup(env.stop)
        self.batch = load(ROOT, "dispatch-batch.py", "reason_batch")
        self.allocation = _stage_allocations()["balanced"]

    def place(self, route, scores, counts=EVEN, limited=()):
        with batch_patches(self.batch, scores, counts, limited):
            placed, _independence, diagnostics = self.batch.assign_harnesses(
                route, route["nodes"], allow_degraded=True, jobs=Path(os.devnull))
        return [adapter for _node, adapter, _hop, _ordinal in placed], diagnostics["allocation_reason"]

    def test_two_legs_on_different_harnesses(self):
        # the second leg can run only on claude; usage favours claude for the first leg as well
        only_claude = {"primary": ["claude"], "relief": [], "last_resort": [], "promote_relief_below": 0}
        legs, reason = self.place(_batch_route(self.allocation, policy=TWO, second_policy=only_claude),
                                  {"claude": 90.0, "codex": 30.0})
        self.assertEqual((legs, reason["codes"]), (["codex", "claude"], ["spread-legs"]))
        self.assertEqual(reason["facts"]["against_legs"], {"plan": "claude", "plan-alt": "claude"})
        # a review pair weighs the usage share first: the same facts put both legs on claude
        legs, reason = self.place(_batch_route(self.allocation, policy=TWO, second_policy=only_claude, review=True),
                                  {"claude": 90.0, "codex": 30.0})
        self.assertEqual((legs, reason["codes"]), (["claude", "claude"], ["more-usage-left"]))
        # two legs that may go either way and tie on everything else: the set order
        legs, reason = self.place(_batch_route(self.allocation, policy=TWO), {"claude": 90.0, "codex": 30.0})
        self.assertEqual((sorted(legs), reason["codes"]), (["claude", "codex"], ["tie-order"]))

    def test_a_leg_near_its_limit(self):
        # claude leads on recent attempts; at 10% it is past the 85% gate, so both legs go to codex
        review = _batch_route(self.allocation, policy=TWO, review=True)
        busy = {"claude": 0, "codex": 9, "opencode": 0}
        legs, reason = self.place(review, {"claude": 10.0, "codex": 30.0}, busy)
        self.assertEqual((legs, reason["codes"]), (["codex", "codex"], ["others-near-limit"]))
        self.assertEqual(self.place(review, {"claude": 20.0, "codex": 30.0}, busy)[0], ["claude", "claude"])
        # without those attempts codex leads on usage anyway: the usage is the reason
        legs, reason = self.place(review, {"claude": 10.0, "codex": 30.0})
        self.assertEqual((legs, reason["codes"]), (["codex", "codex"], ["more-usage-left"]))

    def test_a_pinned_group_is_named(self):
        legs, reason = self.place(_batch_route(self.allocation, policy=TWO, pin="codex"), {"claude": 90.0, "codex": 30.0})
        self.assertEqual((legs, reason["codes"]), (["codex", "codex"], ["named"]))

    def test_the_ledger_keeps_the_reason_only_for_the_placed_harness(self):
        legs, reason = self.place(_batch_route(self.allocation, policy=TWO, review=True), {"claude": 90.0, "codex": 30.0})
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.object(self.batch, "record_allocation_receipt", return_value=None) as record:
            self.batch._persist_leg_allocations(
                Path(home), {"route_id": "rt-x", "nodes": []}, {"allocation_reason": reason},
                [{"launch_state": "started", "node": "plan", "adapter": "claude"},
                 {"launch_state": "started", "node": "plan-alt", "adapter": "codex"}])
        self.assertEqual(record.call_args_list[0].kwargs["reason"], reason)
        self.assertIsNone(record.call_args_list[1].kwargs["reason"])  # placed on claude, started on codex


# ---------------------------------------------------------------------------
# 3. Where the reason is shown and recorded
# ---------------------------------------------------------------------------

def translator(lang):
    spec = importlib.util.spec_from_file_location("reason_ui_text", ROOT / "tools" / "i18n" / "ui_text.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return lambda key, **fields: module.text(key, lang, **fields)


class WordsTest(unittest.TestCase):
    INTERNAL = ("띠", "relief", "gate", "weight", "affinity", "primary", "band", "deficit", "bias")

    def test_every_code_has_plain_words_in_both_languages(self):
        messages = json.loads((ROOT / "tools/i18n/messages.json").read_text(encoding="utf-8"))["messages"]
        for code in (*DA.REASON_CODES, DA.REASON_NONE):
            with self.subTest(code=code):
                entry = messages["allocation.reason." + code]
                self.assertEqual(set(entry), {"en", "ko"})
                for lang in ("en", "ko"):
                    self.assertFalse([word for word in self.INTERNAL if word in entry[lang].lower()], entry[lang])
        for key in [key for key in messages if key.startswith("allocation.reason.")]:
            self.assertIn(key.rsplit(".", 1)[1], (*DA.REASON_CODES, DA.REASON_NONE), key)

    def test_reason_words_and_receipt_value(self):
        ko, en = translator("ko"), translator("en")
        reason = {"codes": ["more-usage-left", "fewer-recent"], "facts": {}}
        self.assertEqual(DA.reason_words(reason, ko), "남은 사용량이 더 많음 · 최근에 덜 맡긴 쪽")
        self.assertEqual(DA.reason_words(reason, en), "more usage left · fewer recent assignments")
        self.assertEqual(DA.reason_words(None, ko), "자동 배분")
        self.assertEqual(DA.reason_words({"codes": ["not-a-code"]}, en), "automatic allocation")
        self.assertEqual(DA.reason_value(reason), "more-usage-left+fewer-recent")
        self.assertEqual(DA.reason_value(None), "none")
        self.assertEqual(DA.parse_reason_value("more-usage-left+fewer-recent")["codes"], reason["codes"])
        self.assertIsNone(DA.parse_reason_value("none"))


class CardLineTest(unittest.TestCase):
    PEERS = {"primary": ["claude", "codex"], "relief": [], "last_resort": [], "promote_relief_below": 0}

    def setUp(self):
        import work_intent
        self.WI = work_intent
        self.ko, self.en = translator("ko"), translator("en")

    def route(self, owner=None):
        allocation = {"strategy": "balanced", "window": 30, "usage_gate_used_percent": 85,
                      "harness_order": list(HARNESSES), "harness_weights": {"codex": 0.5}}
        return {"route_id": "rt-card", "capability": "autopilot-code", "dispatch_allocation": allocation,
                "owner_harness_policy": dict(self.PEERS), "owner_model_profile": "deep",
                "selection_pins": {"contract_version": 1}, "work_request": {"text": "x", "owner_harness": owner},
                "nodes": []}

    def lines(self, route, scores, t, launches=None, counts=EVEN):
        return self.WI.harness_choice_lines(route, t=t, scores=scores, launches=launches, enabled=HARNESSES,
                                            counts=counts)

    def test_before_the_start_the_line_is_planned(self):
        scores = {"claude": 60.0, "codex": 60.0, "opencode": None}
        self.assertEqual(self.lines(self.route(), scores, self.ko),
                         ["하네스: owner claude(예정) · 설정에서 더 많이 맡기는 쪽 — 남은 사용량 claude 60% · codex 60%"])
        self.assertEqual(self.lines(self.route(), scores, self.en),
                         ["Harness: owner claude (planned) · set to take a larger share — usage left claude 60% · codex 60%"])
        self.assertEqual(self.lines(self.route(), {"claude": 12.0, "codex": 16.0}, self.ko),
                         ["하네스: owner codex(예정) · 다른 쪽은 사용량 한도에 가까움 — 남은 사용량 codex 16% · claude 12%"])
        self.assertEqual(self.lines(self.route(), {"claude": 10.0, "codex": 60.0}, self.ko),
                         ["하네스: owner codex(예정) · 남은 사용량이 더 많음 — 남은 사용량 codex 60% · claude 10%"])

    def test_after_the_start_the_line_is_what_ran_and_why(self):
        receipt = ("worker_type=owner\nstatus=eligible\nadapter=codex\nselection_source=configured-balanced\n"
                   "capacity_headroom.claude=10.0\ncapacity_headroom.codex=60.0\ncapacity_headroom.opencode=unknown\n"
                   "allocation_reason=others-near-limit\nallocation_reason_against=claude\nadapter=codex\n")
        # the cached gauges say claude now, but codex is what the selector chose and started
        lines = self.lines(self.route(), {"claude": 90.0, "codex": 60.0}, self.ko, launches=[{"receipt": receipt}])
        self.assertEqual(lines, ["하네스: owner codex · 다른 쪽은 사용량 한도에 가까움 — 남은 사용량 codex 60% · claude 10%"])
        unattributed = receipt.replace("allocation_reason=others-near-limit\nallocation_reason_against=claude\n",
                                       "allocation_reason=none\n")
        self.assertEqual(self.lines(self.route(), {}, self.ko, launches=[{"receipt": unattributed}]),
                         ["하네스: owner codex · 자동 배분 — 남은 사용량 codex 60%"])

    def test_a_named_owner_keeps_todays_line(self):
        scores = {"claude": 94.0, "codex": 16.0, "opencode": None}
        self.assertEqual(self.lines(self.route(owner="codex"), scores, self.ko),
                         ["하네스: owner codex(지정) · 지금 자동 배분이면 claude — 남은 사용량 codex 16% · claude 94%"])
        named = ("worker_type=owner\nadapter=codex\nselection_source=explicit\nexplicit_adapter=codex\n"
                 "allocation_reason=named\n")
        self.assertEqual(self.lines(self.route(), scores, self.ko, launches=[{"receipt": named}]), [])

    def test_an_unknown_gauge_is_named_unknown(self):
        self.assertEqual(self.lines(self.route(), {"claude": None, "codex": 30.0}, self.ko),
                         ["하네스: owner claude(예정) · 사용량을 모르는 쪽은 절반 남은 것으로 봄 · 설정에서 더 많이 맡기는 쪽"
                          " — 남은 사용량 claude 모름 · codex 30%"])


class OwnerReceiptTest(unittest.TestCase):
    def run_owner(self, scores, extra=(), config_text=None):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            config = base / "dispatch-defaults.yaml"
            config.write_text(config_text or PREVIEW_CONFIG, encoding="utf-8")
            (base / "jobs.log").write_text("", encoding="utf-8")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": str(base / "home"),
                   "XDG_CONFIG_HOME": str(base / "xdg"), "XDG_STATE_HOME": str(base / "state"),
                   "XDG_DATA_HOME": str(base / "data"), "AGENT_HOME": str(base / "agent-home"),
                   "DISPATCH_DEFAULTS_CONFIG": str(config), "HARNESS_CAPACITY_SCORES": scores,
                   "AGENT_DISPATCH_JOBS": str(base / "jobs.log"), "FLEET_USAGE_STATE_DIR": str(base / "usage"),
                   "CODEX_HOME": str(base / "codex"), "CLAUDE_CONFIG_DIR": str(base / "claude"),
                   "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": str(ROOT)}
            result = subprocess.run(
                [sys.executable, str(ROOT / "utilities/dispatch-owner.py"), "--dry-run", "--worktree", str(ROOT),
                 "--slug", "owner-test", "--capability", "autopilot-code", "--capability-mode", "debug",
                 "--qa", "standard", "--intensity", "standard", "--dispatch-depth", "1", "--worker-type", "owner",
                 "--assigned-contract", "autopilot-code", "--owner", "autopilot-code", "--model-profile", "deep",
                 "--jobs", str(base / "jobs.log"), "--log-dir", str(base / "logs"), *extra],
                text=True, capture_output=True, env=env)
        return result

    def test_the_owner_receipt_names_its_reason(self):
        # the user's settings favour claude; at 12% it is past the 85% gate, so codex goes
        result = self.run_owner("claude:12,codex:25,opencode:80")
        self.assertIn("adapter=codex\n", result.stdout, result.stderr)
        self.assertIn("allocation_reason=others-near-limit\nallocation_reason_against=claude\n", result.stdout)
        named = self.run_owner("claude:12,codex:25,opencode:80", ("--adapter", "claude"))
        self.assertIn("allocation_reason=named\n", named.stdout, named.stderr)

    def test_the_legacy_owner_order_names_no_reason_and_its_fallback_does(self):
        legacy = "schema_version: 1\ndepth1_owner: [claude]\nopencode:\n  relief_only: true\ncapabilities:\n"
        ordered = self.run_owner("claude:50,codex:80,opencode:80", config_text=legacy)
        self.assertIn("adapter=claude\nselection_source=configured-normal\n", ordered.stdout, ordered.stderr)
        self.assertIn("allocation_reason=none\n", ordered.stdout)
        fallback = self.run_owner("claude:0,codex:80,opencode:80", config_text=legacy)
        self.assertIn("selection_source=eligibility-fallback\n", fallback.stdout, fallback.stderr)
        self.assertIn("allocation_reason=fallback-outside-set\n", fallback.stdout)


class LedgerTest(unittest.TestCase):
    def test_rows_and_readers_carry_the_reason(self):
        receipt = load(ROOT, "dispatch_allocation_receipt.py", "reason_ledger")
        reason = {"codes": ["fewer-recent"], "facts": {"chosen": "codex", "against": "claude"}}
        with tempfile.TemporaryDirectory() as home:
            jobs = Path(home) / "jobs.log"
            common = dict(route_id="rt-ledger", route_node="stage", writer="stage-dispatch-fallback.py",
                          agent_home=home, jobs=jobs)
            receipt.record_allocation_receipt(child_harness="codex", reason=reason, **common)
            receipt.record_allocation_receipt(child_harness="claude", **common)
            rows = receipt.read_rows(agent_home=home, jobs=jobs)
        self.assertEqual([row["reason"] for row in rows], [["fewer-recent"], None])
        self.assertEqual(rows[0]["reason_facts"], reason["facts"])
        self.assertIn("child=codex why=fewer-recent hop=", receipt.format_row(rows[0]))
        self.assertIn("child=claude why=none hop=", receipt.format_row(rows[1]))
        self.assertEqual(receipt.summarize(rows)["by_reason"], {"fewer-recent": {"codex": 1}, "none": {"claude": 1}})


PREVIEW_CONFIG = """schema_version: 4
harnesses:
  enabled: [claude, codex, opencode]
profiles:
  deep:
    primary: [claude, codex]
    relief: []
    last_resort: []
    promote_relief_below: 0
  balanced-deep:
    primary: [claude, codex]
    relief: []
    last_resort: [opencode]
    promote_relief_below: 0
  balanced:
    primary: [claude, codex]
    relief: []
    last_resort: [opencode]
    promote_relief_below: 0
  light:
    primary: [claude, codex]
    relief: []
    last_resort: [opencode]
    promote_relief_below: 0
  mini:
    primary: [claude, codex]
    relief: []
    last_resort: [opencode]
    promote_relief_below: 0
allocation:
  strategy: balanced
  window: 30
  usage_gate_used_percent: 85
  depth_affinity_weight: 0.85
  usage_headroom_exponent: 2
  harness_weights:
    opencode: 0.2
    codex: 0.5
  depth_affinity:
    owner: claude
    worker: codex
capabilities:
"""


class PreviewTest(unittest.TestCase):
    def run_allocation(self, lang, config=PREVIEW_CONFIG):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "dispatch-defaults.yaml"
            path.write_text(config, encoding="utf-8")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": str(Path(td) / "home"),
                   "XDG_CONFIG_HOME": str(Path(td) / "xdg"), "FLEET_NOW_LANG": lang,
                   "HARNESS_CAPACITY_SCORES": "claude:1,codex:1,opencode:1"}
            result = subprocess.run([sys.executable, str(ROOT / "utilities/dispatch-defaults.py"), "allocation",
                                     "--config", str(path)], text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_the_settings_lines_stay_first_and_unchanged(self):
        lines = self.run_allocation("ko")
        self.assertEqual(lines[:8], ["strategy=balanced", "window=30", "usage_gate_used_percent=85",
                                     "depth_affinity=owner:claude,worker:codex", "depth_affinity_weight=0.85",
                                     "usage_headroom_exponent=2", "harness_order=claude,codex,opencode",
                                     "harness_weights=codex:0.5,opencode:0.2"])
        self.assertTrue(all(line.startswith("preview") for line in lines[8:]), lines[8:])

    def test_every_scene_is_the_selector_on_made_up_facts(self):
        scenes = dict(line.split("=", 1) for line in self.run_allocation("ko")[8:])
        self.assertEqual(set(scenes), {"preview", "preview.same", "preview.near_limit", "preview.all_near_limit",
                                       "preview.reset_soon", "preview.reset_unknown", "preview.light",
                                       "preview.named"})
        # live gauges (HARNESS_CAPACITY_SCORES above) are not read: the scenes use their own facts
        self.assertTrue(scenes["preview.same"].endswith(
            "→ 하네스: owner claude · 설정에서 더 많이 맡기는 쪽 — 남은 사용량 claude 60% · codex 60%"))
        self.assertTrue(scenes["preview.near_limit"].endswith(
            "→ 하네스: owner codex · 다른 쪽은 사용량 한도에 가까움 — 남은 사용량 codex 25% · claude 12%"))
        self.assertTrue(scenes["preview.all_near_limit"].endswith(
            "→ 하네스: owner codex · 모두 사용량 한도에 가까움 · 남은 사용량이 더 많음 — 남은 사용량 codex 12% · claude 7%"))
        self.assertIn("→ 하네스: worker codex · 가벼운 일끼리 골고루 · 최근에 덜 맡긴 쪽", scenes["preview.light"])
        self.assertTrue(scenes["preview.named"].endswith(
            "→ 하네스: owner codex(지정) · 지금 자동 배분이면 claude — 남은 사용량 codex 40% · claude 80%"))
        # the same facts through `choose` directly give the same harness the scene names
        user = EXTRAS["user"]
        direct = CAP.choose(TWO, OK, {"claude": 5, "codex": 5}, list(HARNESSES), {"claude": 12.0, "codex": 25.0},
                            strategy="balanced", usage_gate_used_percent=85, **{**user, "preference_order": None})
        self.assertIn(f"owner {direct.name} ·", scenes["preview.near_limit"])

    def test_english_scenes_and_a_strategy_without_usage(self):
        scenes = dict(line.split("=", 1) for line in self.run_allocation("en")[8:])
        self.assertTrue(scenes["preview.same"].startswith("Equal conditions — usage left claude 60% · codex 60%"))
        self.assertIn("→ Harness: owner codex · the other is near its usage limit", scenes["preview.near_limit"])
        legacy = PREVIEW_CONFIG.replace("strategy: balanced", "strategy: least-recent-attempts")
        self.assertEqual(self.run_allocation("en", legacy)[-1],
                         "preview=No preview: strategy least-recent-attempts does not choose by usage")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--emit"]:
        print(json.dumps(emit(Path(sys.argv[2]).resolve()), indent=1, sort_keys=True))
        raise SystemExit(0)
    unittest.main()
