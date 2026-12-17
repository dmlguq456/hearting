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
def batch_patches(batch, scores, counts, limited=(), enabled=HARNESSES, ordinal=None):
    def resolve(route, node, adapter, parent_identity=None):
        if adapter not in HARNESSES:
            raise batch.DISPATCH_NODE.DispatchNodeError("dispatch-evidence-no-eligible-fallback", adapter=adapter)
        return batch.DISPATCH_NODE.CheckedSelection({"status": "supported", "child_harness": adapter},
                                                    {"child_harness": adapter, "status": "supported"},
                                                    "same-harness-headless",
                                                    1 + HARNESSES.index(adapter) if ordinal is None else ordinal)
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
WEEK = 7 * 24 * 3600.0
NOW = 1_000_000.0
# The user's owner settings: claude preferred at 0.85, codex weight 0.5, exponent 2, gate 85.
USER_OWNER = {"preferred": "claude", "affinity_weight": 0.85, "headroom_exponent": 2,
              "harness_weights": {"codex": 0.5, "opencode": 0.2}}


def reset(left, hours):
    """A gauge with `left` % left whose one-week window resets in `hours`."""
    return CAP.windows_score([(100.0 - left, NOW + hours * 3600, WEEK)], NOW)


FIVE_HOURS = 5 * 3600.0


def two_windows(short, week):
    """A gauge read from a five-hour and a one-week window, each `(left %, hours to reset or None)`."""
    return CAP.windows_score([(100.0 - left, None if hours is None else NOW + hours * 3600, length)
                              for (left, hours), length in ((short, FIVE_HOURS), (week, WEEK))], NOW)


def choose(scores, *, policy=TWO, counts=EVEN, states=OK, strategy="balanced", gate=85, order=HARNESSES, **extra):
    return CAP.choose(policy, states, counts, list(order), scores, strategy=strategy,
                      usage_gate_used_percent=gate, **extra)


# ---------------------------------------------------------------------------
# The rule, written out here on its own so the tests do not read it back from the code:
# set each named term equal between the chosen harness and the one it was compared with,
# put the chosen harness last in the set order (ties go against it), and select again.
# ---------------------------------------------------------------------------

def _factor(value):
    raw = getattr(value, "raw_headroom", value)
    if value is None or raw is None or float(raw) == 0 or float(value) == float(raw):
        return 1.0
    return float(value) / float(raw)


def _plain(raw, factor):
    if raw is None:
        return None
    adjusted = float(raw) * factor
    return CAP._CapacityScore(adjusted, float(raw)) if adjusted != float(raw) else float(raw)


def _raw(value):
    return getattr(value, "raw_headroom", value)


def _multiplier(name, members, preferred, weight):
    if preferred is None or preferred not in members or weight == 0.5 or len(members) == 1:
        return 1.0
    return weight if name == preferred else (1.0 - weight) / (len(members) - 1)


def equalized(kw, head, steps):
    """`kw` (the shared selector's inputs) with every term in `steps` set equal; see above."""
    kw = {**kw, "policy": {key: (list(value) if isinstance(value, list) else value)
                           for key, value in kw["policy"].items()},
          "scores": dict(kw["scores"]), "counts": dict(kw["counts"]),
          "harness_weights": dict(kw.get("harness_weights") or {})}
    kw["declared_order"] = [name for name in kw["declared_order"] if name != head] + [head]
    names = {step.partition(":")[0] for step in steps}
    original = dict(kw["scores"])
    bands = ("primary", "relief", "last_resort")
    band_of = {name: band for band in bands for name in kw["policy"].get(band, [])}
    bias = None
    for step in steps:
        name, _sep, other = step.partition(":")
        if name == "unknown":
            source, target = (other, head) if original.get(head) is None else (head, other)
            kw["scores"][target] = original.get(source)
        elif name == "raw":
            kw["scores"][head] = _plain(_raw(original[other]), 1.0 if "reset-own" in names else _factor(original[head]))
        elif name == "reset-own" and "raw" not in names:
            kw["scores"][head] = _plain(_raw(original[head]), 1.0)
        elif name == "reset-other":
            kw["scores"][other] = _plain(_raw(original[other]), 1.0)
        elif name == "count":
            kw["counts"][head] = kw["counts"].get(other, 0)
        elif name == "share":
            members = [n for n in kw["policy"][band_of[head]]
                       if not str(kw["states"].get(n, "unknown")).startswith("limited")]
            pref, weight = kw.get("preferred"), kw.get("affinity_weight", 0.5)
            mine = _multiplier(head, members, pref, weight)
            kw["harness_weights"][head] = (_multiplier(other, members, pref, weight)
                                           * kw["harness_weights"].get(other, 1.0) / mine)
        elif name in ("gate", "all-gated"):
            kw["usage_gate_used_percent"] = 101
        elif name == "band":
            for band in bands:
                kw["policy"][band] = [n for n in kw["policy"].get(band, []) if n != other]
            kw["policy"][band_of[head]] = kw["policy"][band_of[head]] + [other]
        elif name == "promote":
            kw["policy"]["promote_relief_below"] = 0
        elif name == "owner-order":
            kw["preference_order"] = None
        elif name == "preference":
            kw["preferred"] = None
        elif name == "bias":
            bias = ""
    return kw, bias


def reselect(kw, head, steps):
    kw, bias = equalized(kw, head, steps)
    env = {"HARNESS_CAPACITY_BIAS": bias} if bias is not None else {}
    with mock.patch.dict(os.environ, env):
        return CAP.select(kw.pop("policy"), kw.pop("states"), kw.pop("counts"), kw.pop("declared_order"),
                          kw.pop("scores"), **kw)[0]


def stated_terms_decide(test, kw, choice):
    """The rule's check: each stated term alone changes the pick, or (two terms) both together do."""
    steps = choice.reason["facts"]["step"]
    head = choice.name
    alone = [reselect(kw, head, (step,)) != head for step in steps]
    if all(alone):
        return
    test.assertEqual(len(steps), 2, (kw, choice.reason))
    test.assertNotEqual(reselect(kw, head, tuple(steps)), head, (kw, choice.reason))


def stated_words_hold(test, kw, choice):
    """The words check: every code the selection says is true of the values it used (`words_hold`)."""
    options = {k: v for k, v in kw.items() if k not in ("policy", "states", "counts", "declared_order", "scores")}
    checked = CAP.reason_words_hold(choice.reason, kw["policy"], kw["states"], kw["counts"], kw["declared_order"],
                                    kw["scores"], **options)
    test.assertEqual([item for item in checked if not item[2]], [], (kw, choice.reason))
    said = [code for code in choice.reason["codes"] if code in CAP._WORDS_HOLD]
    test.assertEqual(sorted({code for code, _other, _holds in checked}), sorted(said), choice.reason)


def inputs(scores, *, policy=TWO, counts=EVEN, states=OK, strategy="balanced", gate=85, order=HARNESSES, **extra):
    return {"policy": policy, "states": states, "counts": counts, "declared_order": list(order), "scores": scores,
            "strategy": strategy, "usage_gate_used_percent": gate, **extra}


class ReasonIsTheDecidingFactTest(unittest.TestCase):
    """Each code: an input that yields it, the same input with only that fact set equal picks another
    harness, and an input where the fact is true but did not decide, where the code must not appear."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": ""})
        env.start()
        self.addCleanup(env.stop)

    def check(self, kw, name, codes, *, absent=()):
        choice = CAP.choose(kw["policy"], kw["states"], kw["counts"], kw["declared_order"], kw["scores"],
                            **{k: v for k, v in kw.items()
                               if k not in ("policy", "states", "counts", "declared_order", "scores")})
        self.assertEqual(choice.name, name, choice.reason)
        self.assertEqual(choice.reason["codes"], codes, choice.reason)
        for code in absent:
            self.assertNotIn(code, choice.reason["codes"])
        if codes and codes != ["only-one"]:
            stated_terms_decide(self, kw, choice)
        stated_words_hold(self, kw, choice)
        return choice

    def test_select_returns_the_same_four_values_as_choose(self):
        scores = {"claude": 60.0, "codex": 40.0, "opencode": 10.0}
        choice = choose(scores, policy=POLICIES["tail"], counts={"claude": 3, "codex": 1, "opencode": 0})
        self.assertEqual(CAP.select(POLICIES["tail"], OK, {"claude": 3, "codex": 1, "opencode": 0}, list(HARNESSES),
                                    scores, strategy="balanced", usage_gate_used_percent=85), tuple(choice[:4]))

    def test_only_one(self):
        limited = {**OK, "codex": "limited(test)"}
        choice = self.check(inputs({"claude": 40.0, "codex": 80.0}, states=limited), "claude", ["only-one"])
        self.assertEqual(choice.reason["facts"]["excluded"], {"codex": "limited(test)"})
        self.assertEqual(choose({"claude": 40.0, "codex": 80.0}).name, "codex")

    def test_more_usage_left(self):
        self.check(inputs({"claude": 80.0, "codex": 40.0}), "claude", ["more-usage-left"])
        self.check(inputs({"claude": 80.0, "codex": 40.0}, strategy="capacity-aware"), "claude", ["more-usage-left"])

    def test_more_usage_left_is_not_said_when_a_reset_decided(self):
        # R1: codex 46% · claude 45% resetting in 150h. The 1-point gap does not decide: with the
        # same quota left codex still goes first; without claude's long reset claude would.
        choice = self.check(inputs({"claude": reset(45.0, 150), "codex": 46.0}, **USER_OWNER), "codex",
                            ["other-resets-later"], absent=["more-usage-left"])
        self.assertEqual(choice.reason["facts"]["reset_hours"], {"claude": 150})
        self.check(inputs({"claude": reset(45.0, 150), "codex": 44.0}, **USER_OWNER), "codex",
                   ["other-resets-later"], absent=["more-usage-left"])

    def test_others_near_limit(self):
        # claude would win on recent attempts once it is outside the gate; codex also has more left
        # (set equal at 10% both are past the gate and the order goes to claude), so both are said.
        self.check(inputs({"claude": 10.0, "codex": 60.0}, counts={"claude": 0, "codex": 9}), "codex",
                   ["others-near-limit", "more-usage-left"])
        first = {**POLICIES["relief"], "promote_relief_below": 0}   # claude first, codex after it
        self.check(inputs({"claude": 10.0, "codex": 60.0}, policy=first), "codex",
                   ["others-near-limit", "more-usage-left"])

    def test_the_gate_is_not_said_when_the_other_would_lose_anyway(self):
        # Without the gate codex still wins on usage: the gate is true of claude but did not decide.
        self.check(inputs({"claude": 10.0, "codex": 60.0}, **USER_OWNER), "codex", ["more-usage-left"],
                   absent=["others-near-limit"])

    def test_a_limit_lifted_by_a_near_reset_is_said_beside_the_gate(self):
        # R2: codex 10% left but resetting in 24h is outside the gate, claude 14% is past it.
        choice = self.check(inputs({"claude": 14.0, "codex": reset(10.0, 24)}, **USER_OWNER), "codex",
                            ["others-near-limit", "limit-lifted-by-reset"], absent=["more-usage-left"])
        self.assertEqual(choice.reason["facts"]["against"], ["claude"])
        self.assertEqual(choice.reason["facts"]["reset_hours"], {"codex": 24})

    def test_every_gated_harness_is_named(self):
        # Two of three past the gate: both are named; the gate-free order is the real order, which
        # puts claude (the preferred) first, not the one with more left.
        policy = POLICIES["tail"]
        choice = self.check(inputs({"claude": 7.0, "codex": 12.0, "opencode": 50.0}, policy=policy, **USER_OWNER),
                            "opencode", ["others-near-limit", "more-usage-left"])
        self.assertEqual(sorted(choice.reason["facts"]["against"]), ["claude", "codex"])
        self.assertEqual(reselect(inputs({"claude": 7.0, "codex": 12.0, "opencode": 50.0}, policy=policy,
                                         **USER_OWNER), "opencode", ("gate",)), "claude")

    def test_all_near_limit(self):
        self.check(inputs({"claude": 12.0, "codex": 8.0}), "claude", ["more-usage-left"])
        self.check(inputs({"claude": 12.0, "codex": 8.0}, counts={"claude": 6, "codex": 0}), "claude",
                   ["all-near-limit", "more-usage-left"])

    def test_resets_soon(self):
        choice = self.check(inputs({"claude": reset(45.0, 2), "codex": 50.0}), "claude", ["resets-soon"],
                            absent=["more-usage-left"])
        self.assertEqual(choice.reason["facts"]["reset_hours"], {"claude": 2})

    def test_other_resets_later(self):
        self.check(inputs({"claude": 50.0, "codex": reset(55.0, 150)}), "claude", ["other-resets-later"],
                   absent=["more-usage-left"])

    def test_a_reset_that_adds_is_not_said_as_saving(self):
        # N2: codex 30% resetting in 10h counts more than it has left; setting that boost equal lets
        # opencode in, but saying the other is saved until it resets would be false. Only the true deciding
        # fact is said.
        three = POLICIES["three"]
        choice = self.check(inputs({"claude": 40.0, "codex": reset(30.0, 10), "opencode": 100.0}, policy=three,
                                   counts={"claude": 0, "codex": 1, "opencode": 1}), "claude", ["fewer-recent"],
                            absent=["other-resets-later"])
        self.assertIn("reset-other:codex", choice.reason["facts"]["unsaid"])

    def test_the_time_beside_a_number_is_that_numbers_window(self):
        # N1: codex has 5% left in its five-hour window, resetting in 12 minutes, and 70% in its week,
        # resetting in 150h. The 5% is shown, so the time beside it is the five-hour window's.
        lifted = two_windows((5.0, 0.2), (70.0, 150))
        choice = self.check(inputs({"claude": 12.0, "codex": lifted}, **USER_OWNER), "codex",
                            ["others-near-limit", "limit-lifted-by-reset"], absent=["resets-soon"])
        self.assertEqual(choice.reason["facts"]["reset_hours"], {"codex": 0})
        # claude's week (60% left, 150h) sets its score, its five-hour window (40%) is shown: no time.
        saved = two_windows((40.0, 0.2), (60.0, 150))
        choice = self.check(inputs({"claude": saved, "codex": 30.0}), "codex", ["other-resets-later"])
        self.assertNotIn("reset_hours", choice.reason["facts"])
        # one window: the time is that window's, as before
        choice = self.check(inputs({"claude": reset(45.0, 150), "codex": 46.0}, **USER_OWNER), "codex",
                            ["other-resets-later"])
        self.assertEqual(choice.reason["facts"]["reset_hours"], {"claude": 150})

    def test_resets_soon_is_said_only_when_the_scoring_window_adds(self):
        # The head's five-hour window resets in 12 minutes, but its week (penalized, 150h) sets the
        # score: removing the reset correction decides, yet "uses its usage left before it resets"
        # is not true of the window that set the score, so nothing about the reset is said.
        mixed = two_windows((40.0, 0.2), (95.0, 150))
        kw = inputs({"claude": mixed, "codex": 30.0}, counts={"claude": 0, "codex": 0})
        choice = CAP.choose(kw["policy"], kw["states"], kw["counts"], kw["declared_order"], kw["scores"],
                            strategy="balanced", usage_gate_used_percent=85)
        self.assertNotIn("resets-soon", choice.reason["codes"])
        stated_words_hold(self, kw, choice)

    def test_the_limit_beside_a_head_under_it_says_why(self):
        # codex 14% left (score 40) and claude 10%: "the other is near its limit" beside a head that
        # also shows under the limit says why the head is not held there, though that alone did not decide.
        lifted = CAP._CapacityScore(40.0, 14.0)
        choice = self.check(inputs({"claude": 10.0, "codex": lifted}, counts={"claude": 0, "codex": 3}), "codex",
                            ["others-near-limit", "limit-lifted-by-reset"])
        self.assertNotIn("reset-own", choice.reason["facts"]["step"])

    def test_an_exact_tie_names_both_sides(self):
        # claude 90% with one recent attempt and codex 30% with none weigh out exactly even.
        choice = self.check(inputs({"claude": 90.0, "codex": 30.0}, counts={"claude": 1, "codex": 0}), "claude",
                            ["tie-order"])
        self.assertEqual(choice.reason["facts"]["against"], ["codex"])
        self.assertEqual(choice.reason["facts"]["usage"], {"claude": 90.0, "codex": 30.0})

    def test_usage_unknown_counts_as_half(self):
        self.check(inputs({"claude": None, "codex": 30.0}, order=("codex", "claude", "opencode")), "claude",
                   ["usage-unknown"])

    def test_set_share(self):
        self.check(inputs({"claude": 60.0, "codex": 60.0}, harness_weights={"codex": 0.5}), "claude", ["set-share"])
        self.check(inputs({"claude": 60.0, "codex": 60.0}, preferred="codex", affinity_weight=0.85), "codex",
                   ["set-share"])

    def test_fewer_recent(self):
        self.check(inputs({"claude": 60.0, "codex": 60.0}, counts={"claude": 3, "codex": 1}), "codex",
                   ["fewer-recent"])

    def test_two_facts_each_deciding(self):
        self.check(inputs({"claude": 80.0, "codex": 40.0}, counts={"claude": 0, "codex": 9}), "claude",
                   ["more-usage-left", "fewer-recent"])

    def test_tie_order(self):
        self.check(inputs({"claude": 60.0, "codex": 60.0}), "claude", ["tie-order"])
        self.check(inputs({"claude": 60.0, "codex": 60.0}, order=("codex", "claude", "opencode")), "codex",
                   ["tie-order"])

    def test_a_tie_is_only_the_order(self):
        # Already tied: no other term is said, though each "set equal" would leave the tie to the order.
        self.check(inputs({"claude": 60.0, "codex": 60.0}, counts={"claude": 2, "codex": 2}), "claude", ["tie-order"],
                   absent=["fewer-recent", "more-usage-left"])

    def test_first_in_order(self):
        policy = {"primary": ["claude"], "relief": [], "last_resort": ["opencode"], "promote_relief_below": 0}
        self.check(inputs({"claude": 40.0, "opencode": 90.0}, policy=policy), "claude", ["first-in-order"])

    def test_first_choice_low(self):
        # codex at claude's 20% would still go first: claude is below the floor either way
        self.check(inputs({"claude": 20.0, "codex": 60.0}, policy=POLICIES["relief"]), "codex",
                   ["first-choice-low"], absent=["more-usage-left"])

    def test_owner_order(self):
        self.check(inputs({"claude": 60.0, "codex": 60.0}, preference_order=["codex", "claude"]), "codex",
                   ["owner-order"])

    def test_owner_and_worker_preference(self):
        kw = inputs({"claude": 80.0, "codex": 60.0}, strategy="capacity-aware", preferred="codex", affinity_weight=0.65)
        choice = CAP.choose(TWO, OK, EVEN, list(HARNESSES), kw["scores"], strategy="capacity-aware",
                            usage_gate_used_percent=85, preferred="codex", affinity_weight=0.65, preferred_for="owner")
        self.assertEqual((choice.name, choice.reason["codes"]), ("codex", ["owner-preference"]))
        self.check(kw, "codex", ["worker-preference"])

    def test_env_bias(self):
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": "codex"}):
            biased = choose({"claude": 80.0, "codex": 60.0})
        self.assertEqual((biased.name, biased.reason["codes"]), ("codex", ["env-bias"]))
        self.assertEqual(choose({"claude": 80.0, "codex": 60.0}).name, "claude")

    def test_light_work(self):
        import work_intent as WI
        allocation = {"strategy": "balanced", "window": 30, "usage_gate_used_percent": 85,
                      "harness_order": list(HARNESSES), "harness_weights": {"codex": 0.2},
                      "split_light_history": True}
        route = {"dispatch_allocation": allocation}
        scores = {"claude": 60.0, "codex": 60.0, "opencode": None}
        light, _order = WI.automatic_choice(route, TWO, 2, scores, enabled=HARNESSES, profile="light",
                                            counts={"claude": 3, "codex": 1})
        # The set share (codex 0.2) would have picked claude: leaving it out decided, so it is said.
        self.assertEqual((light.name, light.reason["codes"]), ("codex", ["light-even", "fewer-recent"]))
        self.assertEqual(light.reason["facts"]["light_shares_pick"], "claude")
        allocation["harness_weights"] = {"claude": 0.2}
        light, _order = WI.automatic_choice(route, TWO, 2, scores, enabled=HARNESSES, profile="light",
                                            counts={"claude": 3, "codex": 1})
        # With the shares kept codex would go first anyway: light work changed nothing, so not said.
        self.assertEqual((light.name, light.reason["codes"]), ("codex", ["fewer-recent"]))

    def test_without_recent_counts_nothing_is_said(self):
        import work_intent as WI
        route = {"dispatch_allocation": {"strategy": "balanced", "window": 30, "usage_gate_used_percent": 85,
                                         "harness_order": list(HARNESSES)}}
        choice, _order = WI.automatic_choice(route, TWO, 1, {"claude": 80.0, "codex": 40.0}, enabled=HARNESSES)
        self.assertEqual((choice.name, choice.reason), ("claude", None))

    def test_least_recent_attempts_ranking(self):
        ranked, reason = DA.rank_harnesses_with_reason(["claude", "codex"], {"claude": 2, "codex": 0})
        self.assertEqual((ranked[0], reason["codes"]), ("codex", ["fewer-recent"]))
        ranked, reason = DA.rank_harnesses_with_reason(["claude", "codex"], {})
        self.assertEqual((ranked[0], reason["codes"]), ("claude", ["tie-order"]))
        self.assertEqual(DA.rank_harnesses_with_reason(["codex"], {})[1]["codes"], ["only-one"])

    def test_nothing_chosen_has_no_reason(self):
        self.assertIsNone(choose({"claude": 60.0, "codex": 60.0}, states=dict.fromkeys(HARNESSES, "limited(x)")).reason)


def random_select_inputs(rng):
    values = [None, 0.0, 5.0, 12.0, 14.0, 15.0, 16.0, 25.0, 40.0, 45.0, 50.0, 60.0, 80.0, 100.0]

    def gauge():
        roll = rng.random()
        if roll < 0.2:
            return reset(rng.choice([5.0, 10.0, 14.0, 30.0, 45.0, 60.0]), rng.choice([1, 2, 24, 80, 150]))
        if roll < 0.35:
            return two_windows((rng.choice([5.0, 10.0, 14.0, 30.0, 45.0, 80.0]), rng.choice([None, 0.2, 1, 2.5, 4])),
                               (rng.choice([5.0, 14.0, 30.0, 60.0, 95.0]), rng.choice([None, 2, 24, 80, 150])))
        return rng.choice(values)

    bands = {"primary": [], "relief": [], "last_resort": []}
    for name in rng.sample(HARNESSES, rng.randint(1, 3)):
        bands[rng.choice(["primary", "primary", "relief", "last_resort"])].append(name)
    bands["promote_relief_below"] = rng.choice([0, 0, 30, 60])
    return inputs({name: gauge() for name in HARNESSES}, policy=bands,
                  counts={name: rng.choice([0, 0, 1, 2, 5, 9]) for name in HARNESSES},
                  states={name: rng.choice(["ok"] * 8 + ["limited(x)"]) for name in HARNESSES},
                  strategy=rng.choice(["balanced", "balanced", "capacity-aware"]),
                  gate=rng.choice([85, 85, 90, 50]), order=rng.sample(HARNESSES, 3),
                  preferred=rng.choice([None, "claude", "codex"]), affinity_weight=rng.choice([0.5, 0.65, 0.85]),
                  headroom_exponent=rng.choice([1, 2]),
                  harness_weights=rng.choice([None, {"codex": 0.5}, {"codex": 0.5, "opencode": 0.2}]),
                  preference_order=rng.choice([None, None, rng.sample(HARNESSES, 3)]))


class StatedTermsDecideTest(unittest.TestCase):
    """The rule over thousands of random inputs: set what the line says equal, select again, and
    another harness must win (the shared selector, the stage order, the batch placement)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"FLEET_USAGE_STATE_DIR": str(Path(tmp.name) / "usage"),
                                           "AGENT_DISPATCH_JOBS": str(Path(tmp.name) / "jobs.log"),
                                           "HARNESS_CAPACITY_BIAS": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_the_shared_selector(self):
        import random
        rng = random.Random(1217)
        checked = 0
        for _case in range(3000):
            kw = random_select_inputs(rng)
            choice = CAP.choose(kw["policy"], kw["states"], kw["counts"], kw["declared_order"], kw["scores"],
                                **{k: v for k, v in kw.items()
                                   if k not in ("policy", "states", "counts", "declared_order", "scores")})
            if choice.name is None:
                continue
            stated_words_hold(self, kw, choice)
            if not choice.reason["codes"] or choice.reason["codes"] == ["only-one"]:
                continue
            stated_terms_decide(self, kw, choice)
            checked += 1
        self.assertGreater(checked, 1000)

    def test_the_stage_order(self):
        import random
        stage = load(ROOT, "stage-dispatch-fallback.py", "reason_property_stage")
        rng = random.Random(1218)
        checked = 0
        for _case in range(1500):
            kw = random_select_inputs(rng)
            allocation = {"strategy": kw["strategy"], "window": 30, "usage_gate_used_percent": kw["usage_gate_used_percent"],
                          "harness_order": kw["declared_order"], "depth_affinity_weight": kw["affinity_weight"],
                          "usage_headroom_exponent": kw["headroom_exponent"]}
            if kw["preferred"]:
                allocation["depth_affinity"] = {"worker": kw["preferred"]}
            if kw["harness_weights"]:
                allocation["harness_weights"] = dict(kw["harness_weights"])
            node = _stage_node(kw["policy"])
            states = {name: ("limited(x)" if str(state).startswith("limited") else "ok")
                      for name, state in kw["states"].items()}

            calls = []

            def head(allocation, policy, scores, counts):
                with stage_patches(stage, scores, counts, states), \
                        mock.patch.object(stage.CAPACITY, "choose", wraps=stage.CAPACITY.choose) as spy:
                    ordered, context = stage.ordered_fallback_hops(
                        _stage_route(allocation), {**node, "harness_policy": policy}, Path(os.devnull))
                calls[:] = spy.call_args_list
                return (ordered[0]["candidates"][0]["child_harness"] if ordered else None), context

            chosen, context = head(allocation, kw["policy"], kw["scores"], kw["counts"])
            reason = (context or {}).get("reason")
            if reason and calls:
                # the words check on the exact inputs the stage gave the selection
                args, options = calls[0]
                options = {k: v for k, v in options.items() if k != "preferred_for"}
                self.assertEqual([item for item in CAP.reason_words_hold(reason, *args, **options) if not item[2]],
                                 [], reason)
            if not reason or not reason["codes"] or reason["codes"] == ["only-one"]:
                continue
            self.assertEqual(reason["facts"]["chosen"], chosen)
            steps = reason["facts"]["step"]

            def again(steps):
                cf, _bias = equalized({**kw, "states": states}, chosen, steps)
                changed = {**allocation, "usage_gate_used_percent": cf["usage_gate_used_percent"],
                           "harness_order": cf["declared_order"]}
                if cf["harness_weights"]:
                    changed["harness_weights"] = cf["harness_weights"]
                if cf["preferred"] is None:
                    changed.pop("depth_affinity", None)
                return head(changed, cf["policy"], cf["scores"], cf["counts"])[0]

            if not all(again((step,)) != chosen for step in steps):
                self.assertEqual(len(steps), 2, reason)
                self.assertNotEqual(again(tuple(steps)), chosen, reason)
            checked += 1
        self.assertGreater(checked, 600)

    def test_the_batch_placement(self):
        """A leg records only what settled that leg alone, and each such code is true of the leg;
        the placement's own reason is one code every leg shares, else none."""
        import random
        batch = load(ROOT, "dispatch-batch.py", "reason_property_batch")
        rng = random.Random(1219)
        checked = 0
        for _case in range(1000):
            kw = random_select_inputs(rng)
            allocation = {"strategy": kw["strategy"], "window": 30, "usage_gate_used_percent": kw["usage_gate_used_percent"],
                          "harness_order": kw["declared_order"], "depth_affinity_weight": kw["affinity_weight"],
                          "usage_headroom_exponent": kw["headroom_exponent"]}
            if kw["preferred"]:
                allocation["depth_affinity"] = {"worker": kw["preferred"]}
            limited = tuple(name for name, state in kw["states"].items() if str(state).startswith("limited"))
            pin = rng.choice([None, None, None, "claude", "codex"])
            route = _batch_route(allocation, review=rng.random() < 0.5, pin=pin, policy=kw["policy"],
                                 second_policy=rng.choice([kw["policy"], {**kw["policy"], "primary": ["claude"],
                                                                          "relief": [], "last_resort": []}]))
            for node in route["nodes"]:
                node["model_profile"] = "balanced-deep"
                if rng.random() < 0.3:
                    node["harness_affinity"] = rng.choice(HARNESSES)
            closure = {"plan": rng.choice(HARNESSES)} if rng.random() < 0.3 else None
            with batch_patches(batch, kw["scores"], kw["counts"], limited, ordinal=1), \
                    mock.patch.object(batch.itertools, "product", wraps=itertools.product) as product:
                try:
                    placed, _i, diagnostics = batch.assign_harnesses(
                        route, route["nodes"], allow_degraded=True, jobs=Path(os.devnull),
                        **({"closure_harnesses": closure} if closure else {}))
                except batch.BatchError:
                    continue
            options = product.call_args.args  # each leg's candidates, as the placement built them
            legs = {str(node["id"]): adapter for node, adapter, _h, _o in placed}
            by_node = diagnostics["allocation_reason_by_node"]
            for node_id, reason in by_node.items():
                node = next(n for n in route["nodes"] if str(n["id"]) == node_id)
                (code,) = reason["codes"]
                self.assertEqual(reason["facts"]["chosen"], legs[node_id])
                index = [str(n["id"]) for n in route["nodes"]].index(node_id)
                holds = {"named": bool(pin) and legs[node_id] == pin,
                         "only-one": len(options[index]) == 1,
                         "closure-reviewer": (closure or {}).get(node_id) == legs[node_id],
                         "stage-affinity": node.get("harness_affinity") == legs[node_id]}[code]
                self.assertTrue(holds, (code, node_id, legs, reason))
                checked += 1
            shared = {tuple(by_node.get(node_id, {}).get("codes") or ()) for node_id in legs}
            group = diagnostics["allocation_reason"]["codes"]
            self.assertEqual(group, list(next(iter(shared))) if len(shared) == 1 else [])
            self.assertFalse(set(group) - {"named", "only-one", "closure-reviewer", "stage-affinity"})
        self.assertGreater(checked, 300)


class StagePathReasonTest(unittest.TestCase):
    """A rule that outranks the automatic order names itself when it placed the head."""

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

    def order(self, *, node=None, scores=None, counts=EVEN, states=OK, pin=None, allocation=None, **kwargs):
        node = node or _stage_node(TWO)
        with stage_patches(self.stage, scores or {"claude": 80.0, "codex": 40.0, "opencode": None}, counts, states):
            ordered, context = self.stage.ordered_fallback_hops(_stage_route(allocation or self.allocation, pin=pin),
                                                                node, Path(os.devnull), **kwargs)
        return [hop["candidates"][0]["child_harness"] for hop in ordered], context

    def test_the_selection_reason_reaches_the_stage_context(self):
        rank, context = self.order()
        self.assertEqual((rank[0], context["reason"]["codes"]), ("claude", ["more-usage-left"]))

    def test_a_person_named_harness_is_named_even_when_the_order_agrees(self):
        rank, context = self.order(pin="codex")
        self.assertEqual((rank[0], context["reason"]["codes"]), ("codex", ["named"]))
        self.assertEqual(context["reason"]["facts"]["before"], ["more-usage-left"])
        rank, context = self.order(pin="claude")   # R3: the automatic head is claude too
        self.assertEqual((rank[0], context["reason"]["codes"]), ("claude", ["named"]))
        self.assertEqual(context["reason"]["facts"]["against"], [])

    def test_the_stage_set_harness_even_when_the_order_agrees(self):
        rank, context = self.order(node=_stage_node(TWO, affinity="codex"))
        self.assertEqual((rank[0], context["reason"]["codes"]), ("codex", ["stage-affinity"]))
        rank, context = self.order(node=_stage_node(TWO, affinity="claude"))
        self.assertEqual((rank[0], context["reason"]["codes"]), ("claude", ["stage-affinity"]))

    def test_a_stage_set_harness_the_gate_holds_back_names_nothing(self):
        # balanced: the gate keeps a gated set harness behind an open one; the rule did not apply.
        rank, context = self.order(node=_stage_node(TWO, affinity="codex"), scores={"claude": 80.0, "codex": 10.0})
        self.assertEqual(rank[0], "claude")
        self.assertNotIn("stage-affinity", context["reason"]["codes"])

    def test_the_closure_check_even_when_the_order_agrees(self):
        rank, context = self.order(closure_harness="codex")
        self.assertEqual((rank[0], context["reason"]["codes"]), ("codex", ["closure-reviewer"]))
        rank, context = self.order(closure_harness="claude")
        self.assertEqual((rank[0], context["reason"]["codes"]), ("claude", ["closure-reviewer"]))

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

    def test_light_work_on_the_stage(self):
        allocation = {**_stage_allocations()["balanced-user"]}
        node = _stage_node(TWO, profile="light")
        rank, context = self.order(node=node, allocation=allocation, scores={"claude": 60.0, "codex": 60.0},
                                   counts={"claude": 1, "codex": 3})
        # light work drops codex's 0.5 weight and worker preference; claude has fewer light attempts
        self.assertEqual(rank[0], "claude")
        self.assertIn("fewer-recent", context["reason"]["codes"])
        self.assertIn("light-even", context["reason"]["codes"])

    def test_a_later_hop_that_started_says_so(self):
        _rank, context = self.order()
        launched = self.stage._recompute_verdicts_for_child(context, "codex")
        self.assertEqual(launched["reason"]["codes"], ["next-after-start-failure"])
        self.assertEqual(launched["reason"]["facts"]["planned"], "claude")
        self.assertEqual(self.stage._recompute_verdicts_for_child(context, "claude")["reason"], context["reason"])

    def test_the_stage_receipt_lines(self):
        _rank, context = self.order(scores={"claude": 50.0, "codex": reset(55.0, 150)})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.stage.emit_allocation(context)
        self.assertIn("allocation_reason=other-resets-later\nallocation_reason_against=codex\n"
                      "allocation_reason_reset_hours=codex:150\n", out.getvalue())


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
        return ([adapter for _node, adapter, _hop, _ordinal in placed], diagnostics["allocation_reason"],
                diagnostics["allocation_reason_by_node"])

    ONLY_CLAUDE = {"primary": ["claude"], "relief": [], "last_resort": [], "promote_relief_below": 0}

    def test_two_legs_on_different_harnesses(self):
        # The placement's own reason (why this whole combination) is not told yet: a leg records
        # only what settled it alone. The leg that can run only on claude says so; the other none.
        legs, reason, by_node = self.place(_batch_route(self.allocation, policy=TWO, second_policy=self.ONLY_CLAUDE),
                                           {"claude": 90.0, "codex": 30.0})
        self.assertEqual((legs, reason["codes"]), (["codex", "claude"], []))
        self.assertEqual({node: value["codes"] for node, value in by_node.items()}, {"plan-alt": ["only-one"]})
        legs, reason, by_node = self.place(_batch_route(self.allocation, policy=TWO, second_policy=self.ONLY_CLAUDE,
                                                        review=True), {"claude": 90.0, "codex": 30.0})
        self.assertEqual((legs, reason["codes"]), (["claude", "claude"], []))
        legs, reason, by_node = self.place(_batch_route(self.allocation, policy=TWO), {"claude": 90.0, "codex": 30.0})
        self.assertEqual((sorted(legs), reason["codes"], by_node), (["claude", "codex"], [], {}))

    def test_a_leg_near_its_limit(self):
        # claude leads on recent attempts; at 10% it is past the 85% gate, so both legs go to codex.
        # The placement is unchanged; its reason is not told, so no leg records one.
        review = _batch_route(self.allocation, policy=TWO, review=True)
        busy = {"claude": 0, "codex": 9, "opencode": 0}
        legs, reason, by_node = self.place(review, {"claude": 10.0, "codex": 30.0}, busy)
        self.assertEqual((legs, reason["codes"], by_node), (["codex", "codex"], [], {}))
        self.assertEqual(self.place(review, {"claude": 20.0, "codex": 30.0}, busy)[0], ["claude", "claude"])

    def test_a_stage_set_harness_and_a_closure_check(self):
        route = _batch_route(self.allocation, policy=TWO)
        route["nodes"][0]["harness_affinity"] = "codex"
        legs, reason, by_node = self.place(route, {"claude": 90.0, "codex": 30.0})
        self.assertEqual(legs[0], "codex")
        self.assertEqual(by_node["plan"]["codes"], ["stage-affinity"])
        self.assertNotIn("plan-alt", by_node)
        self.assertEqual(reason["codes"], [])

    def test_a_pinned_group_is_named(self):
        legs, reason, by_node = self.place(_batch_route(self.allocation, policy=TWO, pin="codex"),
                                           {"claude": 90.0, "codex": 30.0})
        self.assertEqual((legs, reason["codes"]), (["codex", "codex"], ["named"]))
        self.assertEqual({node: value["codes"] for node, value in by_node.items()},
                         {"plan": ["named"], "plan-alt": ["named"]})

    def test_the_ledger_writes_each_legs_own_reason(self):
        legs, reason, by_node = self.place(_batch_route(self.allocation, policy=TWO, second_policy=self.ONLY_CLAUDE),
                                           {"claude": 90.0, "codex": 30.0})
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.object(self.batch, "record_allocation_receipt", return_value=None) as record:
            self.batch._persist_leg_allocations(
                Path(home), {"route_id": "rt-x", "nodes": []},
                {"allocation_reason": reason, "allocation_reason_by_node": by_node},
                [{"launch_state": "started", "node": "plan", "adapter": "codex"},
                 {"launch_state": "started", "node": "plan-alt", "adapter": "claude"}])
            self.batch._persist_leg_allocations(
                Path(home), {"route_id": "rt-x", "nodes": []},
                {"allocation_reason": reason, "allocation_reason_by_node": by_node},
                [{"launch_state": "started", "node": "plan", "adapter": "opencode"}])
        written = [call.kwargs["reason"] for call in record.call_args_list]
        self.assertEqual([value and value["codes"] for value in written], [None, ["only-one"], None])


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

    def test_every_code_has_one_line_saying_when_it_is_true(self):
        # the selection's codes are checked on its values (`words_hold`), the rule codes by the place
        # that writes them (`RULE_CODES`): together exactly the code list, each once
        self.assertEqual(sorted([*CAP._WORDS_HOLD, *DA.RULE_CODES]), sorted(DA.REASON_CODES))
        self.assertFalse(set(CAP._WORDS_HOLD) & set(DA.RULE_CODES))

    def test_reason_words_and_receipt_value(self):
        ko, en = translator("ko"), translator("en")
        reason = {"codes": ["more-usage-left", "fewer-recent"], "facts": {}}
        self.assertEqual(DA.reason_words(reason, ko), "남은 사용량이 더 많음 · 최근에 덜 맡긴 쪽")
        self.assertEqual(DA.reason_words(reason, en), "more usage left · fewer recent assignments")
        self.assertEqual(DA.reason_words(None, ko), "자동 배분")
        self.assertEqual(DA.reason_words({"codes": ["not-a-code"]}, en), "automatic allocation")
        self.assertEqual(DA.reason_value(reason), "more-usage-left+fewer-recent")
        self.assertEqual(DA.reason_words({"codes": ["tie-order"]}, ko), "따져 본 결과가 같아 설정 순서로")
        self.assertEqual(DA.reason_words({"codes": ["tie-order"]}, en), "weighed out even, so the set order decides")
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
                         ["하네스: owner codex(예정) · 다른 쪽은 사용량 한도에 가까움 · 남은 사용량이 더 많음"
                          " — 남은 사용량 codex 16% · claude 12%"])
        self.assertEqual(self.lines(self.route(), {"claude": 10.0, "codex": 60.0}, self.ko),
                         ["하네스: owner codex(예정) · 남은 사용량이 더 많음 — 남은 사용량 codex 60% · claude 10%"])

    def test_a_reset_reason_shows_the_time_to_reset(self):
        scores = {"claude": reset(45.0, 150), "codex": 46.0}
        self.assertEqual(self.lines(self.route(), scores, self.ko),
                         ["하네스: owner codex(예정) · 다른 쪽은 초기화까지 기간의 절반 넘게 남아 아껴 씀"
                          " — 남은 사용량 codex 46% · claude 45%(초기화까지 150시간)"])
        self.assertEqual(self.lines(self.route(), scores, self.en),
                         ["Harness: owner codex (planned) · the other has over half its period left before it resets, so it is saved"
                          " — usage left codex 46% · claude 45% (resets in 150h)"])
        # claude has fewer recent attempts and would go without the gate; codex at 10% resets in 24h
        lifted = {"claude": 14.0, "codex": reset(10.0, 24)}
        self.assertEqual(self.lines(self.route(), lifted, self.ko, counts={"claude": 0, "codex": 5}),
                         ["하네스: owner codex(예정) · 다른 쪽은 사용량 한도에 가까움 · 이쪽은 초기화가 가까워 한도로 보지 않음"
                          " — 남은 사용량 codex 10%(초기화까지 24시간) · claude 14%"])

    def test_the_time_is_shown_only_beside_its_own_window(self):
        # codex 5% in its five-hour window (12 minutes to reset), 70% in its week (150h)
        lifted = {"claude": 12.0, "codex": two_windows((5.0, 0.2), (70.0, 150))}
        self.assertEqual(self.lines(self.route(), lifted, self.ko),
                         ["하네스: owner codex(예정) · 다른 쪽은 사용량 한도에 가까움 · 이쪽은 초기화가 가까워 한도로 보지 않음"
                          " — 남은 사용량 codex 5%(초기화까지 1시간 안) · claude 12%"])
        self.assertEqual(self.lines(self.route(), lifted, self.en),
                         ["Harness: owner codex (planned) · the other is near its usage limit · this one resets soon,"
                          " so its limit is not counted — usage left codex 5% (resets within the hour) · claude 12%"])
        # claude's week sets its score but its five-hour 40% is shown: the reason without a time
        saved = {"claude": two_windows((40.0, 0.2), (60.0, 150)), "codex": 35.0}
        self.assertEqual(self.lines(self.route(), saved, self.ko),
                         ["하네스: owner codex(예정) · 다른 쪽은 초기화까지 기간의 절반 넘게 남아 아껴 씀 — 남은 사용량 codex 35% · claude 40%"])

    def test_an_exact_tie_shows_both_numbers(self):
        # the route sets codex at half a share: claude 90% with one recent attempt, codex 60% with none
        self.assertEqual(self.lines(self.route(), {"claude": 90.0, "codex": 60.0}, self.ko,
                                    counts={"claude": 1, "codex": 0}),
                         ["하네스: owner claude(예정) · 따져 본 결과가 같아 설정 순서로 — 남은 사용량 claude 90% · codex 60%"])

    def test_an_unreadable_registry_is_not_zero_recent_attempts(self):
        # 🟡: a registry that is there but cannot be read gives no counts, so the line says no reason
        route = self.route()
        with tempfile.TemporaryDirectory() as root:
            state = Path(root) / "state"
            (state / "jobs.log").mkdir(parents=True)  # there, and reading it fails
            with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(state / "jobs.log")}):
                self.assertIsNone(self.WI._recent_counts(route, "deep"))
                lines = self.WI.harness_choice_lines(route, t=self.ko, scores={"claude": 60.0, "codex": 60.0},
                                                     enabled=HARNESSES)
            self.assertEqual(lines, ["하네스: owner claude(예정) · 자동 배분 — 남은 사용량 claude 60%"])
            with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(Path(root) / "none" / "jobs.log")}):
                self.assertEqual(self.WI._recent_counts(route, "deep"), EVEN)  # no registry: none recent

    def test_a_card_without_recent_counts_says_no_reason(self):
        route = self.route()
        with mock.patch.object(self.WI, "_recent_counts", return_value=None):
            lines = self.WI.harness_choice_lines(route, t=self.ko, scores={"claude": 60.0, "codex": 60.0},
                                                 enabled=HARNESSES)
        self.assertEqual(lines, ["하네스: owner claude(예정) · 자동 배분 — 남은 사용량 claude 60%"])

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
        several = receipt.replace("allocation_reason_against=claude\n",
                                  "allocation_reason_against=claude,opencode\n"
                                  "allocation_reason_reset_hours=claude:150\n").replace(
            "allocation_reason=others-near-limit", "allocation_reason=other-resets-later")
        self.assertEqual(self.lines(self.route(), {}, self.ko, launches=[{"receipt": several}]),
                         ["하네스: owner codex · 다른 쪽은 초기화까지 기간의 절반 넘게 남아 아껴 씀"
                          " — 남은 사용량 codex 60% · claude 10%(초기화까지 150시간) · opencode 모름"])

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
        # the user's settings favour claude; at 12% it is past the 85% gate, so codex goes; with the
        # same 12% codex would be past it as well and claude would go: both facts decided
        result = self.run_owner("claude:12,codex:25,opencode:80")
        self.assertIn("adapter=codex\n", result.stdout, result.stderr)
        self.assertIn("allocation_reason=others-near-limit+more-usage-left\nallocation_reason_against=claude\n",
                      result.stdout)
        named = self.run_owner("claude:12,codex:25,opencode:80", ("--adapter", "claude"))
        self.assertIn("allocation_reason=named\n", named.stdout, named.stderr)
        self.assertNotIn("allocation_reason_against=", named.stdout)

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
                                       "preview.all_near_limit_balanced", "preview.primary_low",
                                       "preview.reset_soon", "preview.reset_unknown", "preview.light",
                                       "preview.named"})
        # live gauges (HARNESS_CAPACITY_SCORES above) are not read: the scenes use their own facts;
        # each owner scene names its tier
        self.assertEqual(scenes["preview.same"],
                         "조건이 같을 때(owner deep 등급) — 남은 사용량 claude 60% · codex 60% · 최근 맡긴 수 claude 5 · codex 5"
                         " → 하네스: owner claude · 설정에서 더 많이 맡기는 쪽 — 남은 사용량 claude 60% · codex 60%")
        self.assertTrue(scenes["preview.near_limit"].endswith(
            "→ 하네스: owner codex · 다른 쪽은 사용량 한도에 가까움 · 남은 사용량이 더 많음 — 남은 사용량 codex 25% · claude 12%"))
        self.assertTrue(scenes["preview.all_near_limit"].endswith(
            "→ 하네스: owner codex · 모두 사용량 한도에 가까움 · 남은 사용량이 더 많음 — 남은 사용량 codex 12% · claude 7%"))
        # the balanced tier (the owner of most code work) has opencode after the others: the same
        # scarce gauges pick it there, which is why a card can answer otherwise than the deep scene
        self.assertEqual(scenes["preview.all_near_limit_balanced"],
                         "모두 사용량 한도에 가까울 때(owner balanced 등급) — 남은 사용량 claude 7% · codex 12% · opencode 모름"
                         " · 최근 맡긴 수 claude 5 · codex 5 · opencode 0(나중 순서 후보) → 하네스: owner opencode"
                         " · 다른 쪽은 사용량 한도에 가까움 · 사용량을 모르는 쪽은 절반 남은 것으로 봄"
                         " — 남은 사용량 opencode 모름 · codex 12% · claude 7%")
        # light work: opencode had fewer attempts but sits after the others, and the line says what
        # did decide (the order of the tier against opencode, recent attempts against claude)
        # the deep tier with its firsts low: every enabled harness is scored, today still codex
        self.assertTrue(scenes["preview.primary_low"].startswith(
            "먼저 쓰는 쪽의 남은 양이 적을 때(owner deep 등급) — 남은 사용량 claude 7% · codex 12%"))
        self.assertTrue(scenes["preview.primary_low"].endswith(
            "→ 하네스: owner codex · 모두 사용량 한도에 가까움 · 남은 사용량이 더 많음 — 남은 사용량 codex 12% · claude 7%"))
        self.assertIn("opencode 0(나중 순서 후보) → 하네스: worker codex · 이 등급에서 먼저 쓰는 하네스 · 최근에 덜 맡긴 쪽",
                      scenes["preview.light"])
        self.assertNotIn("골고루", scenes["preview.light"])
        self.assertTrue(scenes["preview.named"].startswith("사람이 codex로 지정했을 때(owner deep 등급)"))
        self.assertTrue(scenes["preview.named"].endswith(
            "→ 하네스: owner codex(지정) · 지금 자동 배분이면 claude — 남은 사용량 codex 40% · claude 80%"))
        # the same facts through `choose` directly give the same harness the scene names
        direct = CAP.choose(TWO, OK, {"claude": 5, "codex": 5}, list(HARNESSES), {"claude": 12.0, "codex": 25.0},
                            strategy="balanced", usage_gate_used_percent=85, **USER_OWNER)
        self.assertIn(f"owner {direct.name} ·", scenes["preview.near_limit"])

    def test_english_scenes_and_a_strategy_without_usage(self):
        scenes = dict(line.split("=", 1) for line in self.run_allocation("en")[8:])
        self.assertTrue(scenes["preview.same"].startswith(
            "Equal conditions (owner deep tier) — usage left claude 60% · codex 60%"))
        self.assertIn("→ Harness: owner codex · the other is near its usage limit", scenes["preview.near_limit"])
        self.assertIn("opencode 0 (later-order candidate)", scenes["preview.light"])
        self.assertTrue(scenes["preview.primary_low"].startswith(
            "When the first-choice harnesses have little left (owner deep tier)"))
        legacy = PREVIEW_CONFIG.replace("strategy: balanced", "strategy: least-recent-attempts")
        self.assertEqual(self.run_allocation("en", legacy)[-1],
                         "preview=No preview: strategy least-recent-attempts does not choose by usage")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--emit"]:
        print(json.dumps(emit(Path(sys.argv[2]).resolve()), indent=1, sort_keys=True))
        raise SystemExit(0)
    unittest.main()
