#!/usr/bin/env python3
"""The framed flow from the frame briefs to the first leg: proposals, the card copy, approvals,
the interview, automatic direction and every none ending.

The shared setup is in framed_start_fixture.py; the other parts are framed_start.legs.test.py
(first-leg preparation, failure table, replay) and framed_start.restart.test.py (pins, leg plan,
restart at each boundary).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import copy
import hashlib
import io
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
# Other suites load these through framed_start.test.py.
from framed_start_fixture import (  # noqa: E402,F401
    brief, CODE_STAGED, D, DIRECT, F, FI, full_brief, HERE, L, LAB_SETUP, OwnCheckout, P, patch_split,
    PinnedStartBase, question, R, ROUTE_LABELS, RP, SourceRepoStartBase, StartBase, T, W,
)


class EntryExecutionScopeTest(StartBase):
    def test_report_choice_compiles_first_leg_instead_of_becoming_none(self):
        approvals = [{"key": "full-run", "leg": 0, "question": "route"}]
        self.set_briefs(LAB_SETUP, LAB_SETUP, approvals=approvals)
        self.set_interview({"legs": [LAB_SETUP], "execution_scope": "report", "entry_approvals": approvals})
        result = self.settle()
        self.assertNotEqual(result.get("state"), "none", result)
        record = self.record()
        self.assertEqual(record["decision"]["selected"], ROUTE_LABELS[0])
        self.assertEqual(record["decision"]["approvals"]["execution_scope"], "report")
        self.assertTrue(record.get("first_leg"))
        self.assertEqual(record["decision"]["first_leg_compose"]["graph"], ["scaffold", "smoke"])

    def test_quick_refine_complete_and_report_compile_without_the_new_preview_wait(self):
        for scope in ("complete", "report"):
            with self.subTest(scope=scope):
                self.tearDown()
                self.setUp()
                approvals = [{"key": "preview", "leg": 0, "question": "route"}]
                refine = {"capability": "autopilot-refine", "shape": "solo", "why": "preview and refine"}
                self.set_briefs(refine, refine, approvals=approvals)
                self.set_interview({"legs": [refine], "execution_scope": scope, "entry_approvals": approvals})
                self.settle()
                route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
                self.assertEqual(route["entry_execution_scope"], scope)
                self.assertNotIn("preview-disposition", route.get("human_gates", []))
                self.assertFalse(any("preview-disposition" in node.get("inline_human_gates", [])
                                     for node in route["nodes"]))
                self.assertEqual(R.verify_route(route)["entry_execution_scope"], scope)

    def test_staged_refine_report_stops_at_review_and_complete_keeps_the_full_graph(self):
        approvals = [{"key": "preview", "leg": 0, "question": "route"}]
        refine = {"capability": "autopilot-refine", "shape": "staged",
                  "graph": ["review", "transaction"], "why": "review and refine"}
        self.set_briefs(refine, refine, approvals=approvals)
        self.set_interview({"legs": [refine], "execution_scope": "report", "entry_approvals": approvals})
        self.settle()
        record = self.record()
        self.assertEqual(record["decision"]["first_leg_compose"]["graph"], ["review"])
        route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        self.assertNotIn("preview-disposition", route.get("human_gates", []))
        self.assertEqual(R.verify_route(route)["entry_execution_scope"], "report")


class SelectedLegTest(StartBase):
    def test_a164_2_a_direct_proposal_starts_one_first_leg_and_closes_the_frame_route(self):
        notice = io.StringIO()
        with contextlib.redirect_stderr(notice):
            result = self.settle()
        self.assertEqual((result["state"], result["required_action"]), ("inline", "execute-inline"), result)
        self.assertEqual(result["route_decision"]["selected"], ROUTE_LABELS[0])
        record = self.record()
        decision, first = record["decision"], record["first_leg"]
        self.assertEqual(decision["reason"], "")
        self.assertEqual(decision["proposal"]["legs"][0]["shape"], "direct")
        self.assertEqual(len(self.leg_routes()), 1)
        leg = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        self.assertEqual(first["route"]["route_id"], leg["route_id"])
        self.assertEqual(notice.getvalue().count("[경로]"), 1)
        self.assertIn("[경로] autopilot-code · direct(direct) inline", notice.getvalue())
        self.assertIn("route " + leg["route_id"], notice.getvalue())
        replay_notice = io.StringIO()
        with contextlib.redirect_stderr(replay_notice):
            replay = self.settle()
        self.assertEqual((replay["state"], replay["route_id"]), ("inline", leg["route_id"]))
        self.assertNotIn("[경로]", replay_notice.getvalue())
        self.assertEqual(leg["selection"]["shape"], "direct")
        self.assertEqual(leg["parent_cycle_id"], decision["frame_route"]["cycle_id"])
        self.assertEqual(leg["campaign_key"], "framed-key")
        self.assertEqual(leg["route_plan"], {"decision": self.record_path().relative_to(self.root).as_posix(),
                                              "digest": record["digest"], "index": 0})
        self.assertEqual(self.cli_calls, ["complete", "close"])
        self.assertTrue(R.outcome_path(self.path).exists())
        self.assertEqual(P.read_cycle_record(self.root, decision["frame_route"]["cycle_id"])["state"], "sealed")
        self.assertNotIn("next_leg", result)
        self.assertEqual(first["receipt_digest"][:7], "sha256:")
        rows = {row["node"]: row for row in decision["proposals"]}
        self.assertEqual({row["reason"] for row in rows.values()}, {"valid"})
        for node, row in rows.items():                       # the proposal's own text is kept, with its brief digest
            self.assertTrue(row["source"].startswith("route_proposal_v1:"), row)
            self.assertEqual(row["sha256"], RP.file_digest(self.output / "shards" / node / "direction-brief.md"))

    def test_a_staged_proposal_starts_one_registered_owner_and_returns_its_receipt(self):
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})
        notice = io.StringIO()
        with contextlib.redirect_stderr(notice):
            result = self.settle()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(result["parent_next"], "end-turn")          # the owner's own directive, unchanged
        self.assertTrue(result["owner_started"])
        rows = self.registry_rows()
        self.assertEqual(len(rows), 1)
        (leg_path,) = self.leg_routes()
        leg = json.loads(leg_path.read_text(encoding="utf-8"))
        ids = [n["id"] for n in leg["nodes"]]
        self.assertEqual(ids, ["plan", "execute", "test", "report"])
        self.assertNotIn("frame-review", leg["human_gates"])
        self.assertFalse([n for n in leg["nodes"] if R._frame_node(n)])
        self.assertEqual(leg["composed"], True)
        self.assertEqual(leg["route_plan"]["index"], 0)
        self.assertEqual(len(self.leg_calls), 1)                     # one launch, of the owner
        self.assertIn("--prompt-text", self.leg_calls[0])
        task = self.leg_calls[0][self.leg_calls[0].index("--prompt-text") + 1]
        self.assertIn("## Agreed intent", task)
        self.assertIn("direction-brief.md", task)
        record = self.record()
        self.assertEqual(record["first_leg"]["route"]["route_id"], leg["route_id"])
        self.assertEqual(notice.getvalue().count("[경로]"), 1)
        self.assertIn("[경로] autopilot-code · team(standard)", notice.getvalue())
        self.assertIn("route " + leg["route_id"], notice.getvalue())
        self.assertEqual(record["first_leg"]["start_receipt"]["owner_attempt_id"], result["owner_attempt_id"])
        self.assertEqual(self.cli_calls, ["complete", "close"])
        self.assertTrue(R.outcome_path(self.path).exists())

    def test_a_solo_proposal_starts_one_owner_that_runs_without_a_frame_pair(self):
        solo = {"capability": "autopilot-code", "shape": "solo", "why": "one registered worker"}
        self.set_briefs(solo, solo)
        self.set_interview({"legs": [solo]})
        result = self.settle()
        self.assertEqual(result["state"], "running", result)
        (leg_path,) = self.leg_routes()
        leg = json.loads(leg_path.read_text(encoding="utf-8"))
        self.assertEqual([n["id"] for n in leg["nodes"]], ["one-shot"])
        self.assertEqual(leg["selection"]["shape"], "solo")
        self.assertEqual((len(self.leg_calls), len(self.registry_rows())), (1, 1))
        self.assertNotIn("--route-node", self.leg_calls[0])           # no frame launch, only the owner
        self.assertEqual(self.cli_calls, ["complete", "close"])

    def test_a_repeated_start_after_the_ending_returns_the_legs_current_state_and_starts_nothing(self):
        # The owner still runs, so its current state is the receipt the first start stored.
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})
        first = self.settle()
        from dispatch_notice_state import closed_outcome
        closed = closed_outcome(Path(self.path), self.route)
        again = self.settle(closed=closed)
        self.assertEqual({k: v for k, v in again.items() if k != "route_decision"},
                         {k: v for k, v in first.items() if k != "route_decision"})
        self.assertEqual(len(self.leg_calls), 1)
        self.assertEqual(len(self.leg_routes()), 1)
        self.assertEqual(len(self.registry_rows()), 1)
        self.assertEqual(self.cli_calls, ["complete", "close"])

    def test_d11_a_copy_of_the_review_display_legs_selects_the_brief_proposal(self):
        # The legs route_proposal_review shows resolve what the brief left out (mode, intensity).
        legs = [dict(CODE_STAGED, graph=["plan", "execute", "test"]),
                {"capability": "autopilot-refine", "shape": "staged", "graph": ["review", "transaction"], "why": "docs"}]
        self.set_briefs(legs, legs)
        row = W._proposal_review(self.route, self.path, self.jobs)["proposals"][0]
        keys = ("capability", "mode", "shape", "graph", "intensity")
        self.assertNotEqual(row["legs"], [{k: leg[k] for k in keys} for leg in row["proposal"]["legs"]])
        self.assertEqual((row["legs"][1]["mode"], row["legs"][0]["intensity"]), ("default", "standard"))
        self.set_interview({"legs": [{**shown, "why": own["why"]} for shown, own in zip(row["legs"], row["proposal"]["legs"])]})
        result = self.settle()
        decision = self.record()["decision"]
        self.assertEqual((decision["selected"], decision["reason"]), (ROUTE_LABELS[0], ""))   # HEAD: ('none', 'proposal-not-verified')
        self.assertEqual(result["route_decision"]["selected"], ROUTE_LABELS[0], result)
        self.assertEqual(decision["proposal"], row["proposal"])          # the brief's own proposal is recorded, not the copy
        self.assertEqual(len(self.leg_routes()), 1)

    def test_a164_3_two_different_proposals_each_select_their_own_route(self):
        for label_index, leg in ((0, DIRECT), (1, CODE_STAGED)):
            with self.subTest(route=leg["shape"]):
                self.tearDown()
                self.setUp()
                self.set_briefs(DIRECT, CODE_STAGED)
                self.interview = {
                    "schema": FI.SCHEMA, "route_id": self.route["route_id"], "round": 1,
                    "questions": [question("route", kind="choice", labels=("먼저 빠르게", "단계대로", "다르게 할게요"))],
                    "route_proposals": {"question": "route", "by_option": {
                        "먼저 빠르게": {"summary": "a", "legs": [DIRECT], "entry_approvals": []},
                        "단계대로": {"summary": "b", "legs": [CODE_STAGED], "entry_approvals": []}}}}
                self.answers["answers"] = {"route": {"choice": label_index, "note": ""}}
                self.settle()
                record = self.record()
                self.assertEqual(record["decision"]["selected"], ("먼저 빠르게", "단계대로")[label_index])
                leg = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
                self.assertEqual(leg["selection"]["shape"], "direct" if label_index == 0 else "staged")
                self.assertEqual(len(self.leg_routes()), 1)


class CardCopyTest(StartBase):
    """An answer to a card an older runtime drew: the person's choice starts as the card showed it."""
    STRONG = {"capability": "autopilot-code", "shape": "solo", "intensity": "strong", "why": "one registered worker"}

    def mark_briefs(self):
        """What each frame leg's completion marker says about its brief: the bytes the card is made from."""
        for node in F.FRAME_IDS:
            path = self.output / "shards" / node / "direction-brief.md"
            marker = Path(self.jobs).parent / "completion" / self.route["route_id"] / (node + ".json")
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({"evidence": {"path": str(path), "sha256": RP.file_digest(path)}}), encoding="utf-8")

    def answer_card(self, card_intensity, brief_leg=None):
        leg = brief_leg or self.STRONG
        self.set_briefs(leg, leg)
        self.mark_briefs()
        self.set_interview({"legs": [{**leg, "mode": None, "graph": None, "intensity": card_intensity}]})

    def test_a_card_that_showed_standard_for_a_strong_brief_starts_standard(self):
        # The runtime that drew the card lowered {solo, strong} to standard; this one reads the brief as strong.
        self.assertEqual(RP.parse_proposal_with_notes(brief([self.STRONG]))[0]["legs"][0]["intensity"], "strong")
        self.answer_card("standard")
        result = self.settle()
        self.assertEqual(result["state"], "running", result)
        record = self.record()
        self.assertEqual((record["decision"]["selected"], record["decision"]["reason"]), (ROUTE_LABELS[0], ""))
        self.assertEqual(record["decision"]["proposal"]["legs"][0]["intensity"], "standard")
        self.assertEqual(record["decision"]["first_leg_compose"]["intensity"], "standard")
        self.assertIn("card-copy-kept", {note for row in record["decision"]["proposals"] for note in row.get("read_notes", [])})
        (leg_path,) = self.leg_routes()
        leg = json.loads(leg_path.read_text(encoding="utf-8"))
        self.assertEqual((leg["selection"]["shape"], leg["effective_intensity"]), ("solo", "standard"))
        self.assertNotIn("impl-review-alternative", [n["id"] for n in leg["nodes"]])

    def test_the_card_copy_is_shown_as_the_leg_the_person_saw(self):
        self.answer_card("standard")
        row = W._proposal_rows(self.route, self.jobs, *W._framed_cycle(self.route), recorded=self.interview["route_proposals"]["by_option"][ROUTE_LABELS[0]])[0]
        self.assertEqual((row["facts"]["legs"][0]["intensity"], row["proposal"]["legs"][0]["intensity"]), ("standard", "standard"))

    def test_a_brief_changed_after_its_frame_leg_completed_is_not_verified(self):
        self.answer_card("standard")
        for node in F.FRAME_IDS:       # either brief could have drawn the card, so neither may have changed
            path = self.output / "shards" / node / "direction-brief.md"
            path.write_text(path.read_text(encoding="utf-8") + "\nedited later\n", encoding="utf-8")
        self.assert_not_started()

    def test_an_unchanged_brief_that_made_the_card_is_enough_when_the_other_changed(self):
        self.answer_card("standard")
        path = self.output / "shards" / F.FRAME_IDS[0] / "direction-brief.md"
        path.write_text(path.read_text(encoding="utf-8") + "\nedited later\n", encoding="utf-8")
        self.assertEqual(self.settle()["state"], "running")
        self.assertEqual(self.record()["decision"]["proposal"]["legs"][0]["intensity"], "standard")

    def test_without_a_marker_for_the_brief_the_card_copy_is_not_used(self):
        self.answer_card("standard")
        for marker in (Path(self.jobs).parent / "completion" / self.route["route_id"]).glob("frame*.json"):
            marker.unlink()
        self.assert_not_started()

    def test_a_card_copy_stronger_than_the_brief_or_differing_in_anything_else_is_not_used(self):
        standard = dict(self.STRONG, intensity="standard")
        for label, card, leg in (("stronger", "thorough", self.STRONG), ("stronger-than-standard", "strong", standard)):
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                self.answer_card(card, leg)
                self.assert_not_started()
        self.tearDown()
        self.setUp()
        self.answer_card("standard")
        self.interview["route_proposals"]["by_option"][ROUTE_LABELS[0]]["legs"][0]["why"] = "another reason"
        self.assert_not_started()

    # -- the copy names the row and the intensity, never the stages -------------------------------
    EXTRA_STAGE = [{"id": "measure", "unit": "qa/test", "after": "test", "verify": "run the latency script"}]

    def answer_copy(self, brief_leg, copy_leg):
        self.set_briefs(brief_leg, brief_leg)
        self.mark_briefs()
        self.set_interview({"legs": [copy_leg]})

    def started_leg(self):
        result = self.settle()
        self.assertEqual(result["state"], "running", result)
        (leg_path,) = self.leg_routes()
        return self.record()["decision"], json.loads(leg_path.read_text(encoding="utf-8"))

    def test_a_copy_that_adds_stages_or_fields_to_the_briefs_leg_starts_the_briefs_leg(self):
        field = RP.field_vocabulary()[0]
        for label, copy in (("extra-stages", {**CODE_STAGED, "extra_stages": self.EXTRA_STAGE}),
                            ("done-when", {**CODE_STAGED, "done_when": ["the bug no longer reproduces"]}),
                            ("field", {**CODE_STAGED, "field": field})):
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                self.answer_copy(CODE_STAGED, copy)
                decision, route = self.started_leg()
                self.assertEqual(decision["proposal"]["legs"], RP.parse_proposal_with_notes(brief([CODE_STAGED]))[0]["legs"])
                self.assertNotIn("extra_stages", decision["first_leg_compose"])
                self.assertEqual([n["id"] for n in route["nodes"]], ["plan", "execute", "test", "report"])
                self.assertNotIn("card-copy-kept", {n for row in decision["proposals"] for n in row.get("read_notes", [])})

    def test_a_copy_that_leaves_out_the_briefs_extra_stage_starts_the_briefs_stage(self):
        extra = {**CODE_STAGED, "extra_stages": self.EXTRA_STAGE}
        self.answer_copy(extra, CODE_STAGED)
        decision, route = self.started_leg()
        self.assertEqual(decision["proposal"]["legs"][0]["extra_stages"][0]["id"], "measure")
        self.assertEqual([n["id"] for n in route["nodes"]], ["plan", "execute", "test", "plan-measure", "report"])

    def test_the_card_intensity_moves_and_the_briefs_stages_and_end_conditions_stay(self):
        brief_leg = {**self.STRONG, "done_when": ["it works"], "verify": "run it"}
        self.answer_copy(brief_leg, {**self.STRONG, "intensity": "standard", "done_when": ["another end"],
                                     "extra_stages": self.EXTRA_STAGE, "field": RP.field_vocabulary()[0]})
        decision, route = self.started_leg()
        mine = RP.parse_proposal_with_notes(brief([brief_leg]))[0]["legs"][0]
        self.assertEqual(decision["proposal"]["legs"], [{**mine, "intensity": "standard"}])
        self.assertEqual(route["effective_intensity"], "standard")
        self.assertIn("card-copy-kept", {n for row in decision["proposals"] for n in row.get("read_notes", [])})

    def test_a_lower_card_intensity_stands_only_for_a_solo_leg_the_card_showed_as_standard(self):
        staged = {**CODE_STAGED, "intensity": "strong"}
        for label, leg, card in (("staged-strong", staged, "standard"), ("staged-thorough", {**staged, "intensity": "thorough"}, "strong"),
                                 ("solo-thorough-card-quick", {**self.STRONG, "intensity": "thorough"}, "quick"),
                                 ("solo-adversarial-card-strong", {**self.STRONG, "intensity": "adversarial"}, "strong")):
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                self.answer_copy(leg, {**leg, "intensity": card})
                self.assert_not_started()
        for label, intensity in (("thorough", "thorough"), ("adversarial", "adversarial")):
            with self.subTest("solo-" + label):
                self.tearDown()
                self.setUp()
                self.answer_copy({**self.STRONG, "intensity": intensity}, {**self.STRONG, "intensity": "standard"})
                self.assertEqual(self.started_leg()[0]["proposal"]["legs"][0]["intensity"], "standard")

    def test_the_note_is_only_on_a_decision_that_used_the_exception(self):
        solo_standard = dict(self.STRONG, intensity="standard")
        for label, leg in (("solo-standard", solo_standard), ("solo-strong", self.STRONG), ("staged", CODE_STAGED)):
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                self.answer_copy(leg, dict(leg))
                decision, _ = self.started_leg()
                self.assertNotIn("card-copy-kept", {n for row in decision["proposals"] for n in row.get("read_notes", [])})
                self.assertEqual(decision["proposal"]["legs"][0]["intensity"], RP.parse_proposal_with_notes(brief([leg]))[0]["legs"][0]["intensity"])

    def test_each_read_note_is_listed_once(self):
        # A solo leg has no stage to put an extra stage after: the brief's compile names it, and the kept copy must not name it again.
        leg = {**self.STRONG, "extra_stages": self.EXTRA_STAGE}
        self.answer_copy(leg, {**self.STRONG, "intensity": "standard"})
        decision, _ = self.started_leg()
        notes = [n for row in decision["proposals"] for n in row.get("read_notes", [])]
        self.assertIn("card-copy-kept", notes)
        for row in decision["proposals"]:
            self.assertEqual(len(row.get("read_notes", [])), len(set(row.get("read_notes", []))), row)

    def assert_not_started(self):
        result = self.settle()
        self.assertEqual((result["state"], result["selected"]), ("completed", "none"), result)
        self.assertTrue(result["decision_reason"].startswith("proposal-not-verified"), result["decision_reason"])
        self.assertEqual((self.leg_routes(), self.registry_rows()), ([], []))


class NoneEndingTest(StartBase):
    def assert_none(self, reason_prefix, result=None):
        result = result or self.settle()
        self.assertEqual((result["state"], result["required_action"], result["selected"]),
                         ("completed", "compose-route", "none"), result)
        self.assertTrue(result["decision_reason"].startswith(reason_prefix), result["decision_reason"])
        self.assertEqual(self.leg_routes(), [])
        self.assertEqual(self.registry_rows(), [])
        self.assertEqual(self.leg_calls, [])
        self.assertEqual(self.cli_calls, ["complete", "close"])
        self.assertTrue(R.outcome_path(self.path).exists())
        self.assertEqual(P.read_cycle_record(self.root, self.record()["decision"]["frame_route"]["cycle_id"])["state"], "sealed")
        for forbidden in ("next_leg", "parent_next", "parent_next_command"):
            self.assertNotIn(forbidden, result)
        self.assertNotIn("first_leg", self.record())
        return result

    def test_a164_4_an_interview_without_route_proposals_ends_as_before(self):
        del self.interview["route_proposals"]
        self.assert_none("proposal-not-read")

    def test_a164_4_a_declined_route_question_selects_nothing(self):
        self.set_interview({"legs": [DIRECT]}, route_choice=1)
        self.assert_none("route-declined")

    def test_a164_4_an_off_menu_answer_selects_nothing(self):
        self.set_interview({"legs": [DIRECT]}, route_choice="none")
        self.assert_none("route-off-menu")

    def test_a164_4_a_proposal_no_brief_made_is_not_started(self):
        self.set_interview({"legs": [CODE_STAGED]})            # the briefs proposed a direct step
        self.assert_none("proposal-not-verified")

    def test_d11_a_copy_that_differs_from_the_display_in_a_named_field_is_still_not_verified(self):
        legs = [dict(CODE_STAGED, graph=["plan", "execute", "test"]),
                {"capability": "autopilot-refine", "shape": "staged", "graph": ["review", "transaction"], "why": "docs"}]
        changes = {"capability": (1, {"capability": "autopilot-draft"}), "mode": (0, {"mode": "debug"}),
                   "refine-mode": (1, {"mode": "dev"}), "shape": (1, {"shape": "solo", "graph": None}),
                   "graph": (0, {"graph": ["plan", "execute"]}), "intensity": (0, {"intensity": "strong"})}
        for label, (index, change) in changes.items():
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                self.set_briefs(legs, legs)
                shown = [dict(leg) for leg in W._proposal_review(self.route, self.path, self.jobs)["proposals"][0]["legs"]]
                shown[index].update(change)
                self.set_interview({"legs": shown})
                self.assert_none("proposal-not-verified")

    def test_a164_4_briefs_with_no_valid_proposal_end_with_each_reason_recorded(self):
        self.set_briefs(brief([DIRECT], section=False), "## 8. 경로 조립 제안\n\nnothing fenced\n")
        result = self.assert_none("proposal-not-verified")
        rows = {row["node"]: row for row in self.record()["decision"]["proposals"]}
        self.assertEqual(rows["frame"]["reason"], "block-missing")          # section 8 under another title
        self.assertEqual(rows["frame-alternative"]["reason"], "block-missing")

    def test_an_invalid_later_leg_is_cut_and_named_and_a_copy_with_it_is_not_verified(self):
        bad = {"capability": "autopilot-code", "shape": "staged", "graph": ["execute", "no-such-stage"]}
        self.set_briefs([DIRECT, bad], DIRECT)
        self.set_interview({"legs": [DIRECT, bad]})
        self.assert_none("proposal-not-verified")
        rows = {row["node"]: row for row in self.record()["decision"]["proposals"]}
        self.assertEqual((rows["frame"]["reason"], len(rows["frame"]["proposal"]["legs"])), ("valid", 1))
        self.assertRegex(rows["frame"]["read_notes"][0], r"^leg-invalid:1:compose-graph-unknown-node")
        self.assertEqual(rows["frame-alternative"]["reason"], "valid")


class ApprovalTest(StartBase):
    """Start approvals: taken in the one interview, valid only for the leg and parts the user saw."""

    def lab(self, *, approval=True, approval_choice=None, labels=("예, 지금 시작", "아니요, 나중에"), approves=0):
        approvals = [{"key": "full-run", "leg": 0, "question": "run-ok"}] if approval else []
        self.set_briefs(LAB_SETUP, LAB_SETUP, approvals=approvals)
        self.set_interview({"legs": [LAB_SETUP], "entry_approvals": approvals},
                           extra_questions=[question("run-ok", labels=labels, approves=approves)] if approval else (),
                           approval_choice=approval_choice)

    def test_a164_10_a_yes_to_the_approval_starts_the_leg_and_records_what_was_approved(self):
        self.lab()
        result = self.settle()
        self.assertEqual(result["state"], "running", result)
        given = self.record()["decision"]["approvals"]["given"]
        self.assertEqual(given, [{"key": "full-run", "leg": 0, "question": "run-ok", "label": "예, 지금 시작",
                                  "accepted": True, "parts": ["autopilot-lab:full-run"]}])
        task = self.leg_calls[0][self.leg_calls[0].index("--prompt-text") + 1]
        self.assertIn("- full-run for leg 0 (autopilot-lab:full-run): approved", task)
        self.assertEqual(len(self.leg_routes()), 1)

    def test_a_korean_approval_question_id_is_normalized_and_the_start_goes_through(self):
        approvals = [{"key": "full-run", "leg": 0, "question": "문서시작"}]
        self.set_briefs(LAB_SETUP, LAB_SETUP, approvals=approvals)
        normalized = [{"key": "full-run", "leg": 0, "question": "full-run-leg0"}]
        self.set_interview({"legs": [LAB_SETUP], "entry_approvals": normalized},
                           extra_questions=[question("full-run-leg0", labels=("예, 지금 시작", "아니요, 나중에"), approves=0)])
        review = W._proposal_review(self.route, self.path, self.jobs)
        for row in review["proposals"]:
            self.assertEqual(row["reason"], "valid", row)
            self.assertEqual(row["proposal"]["entry_approvals"], normalized)
            self.assertEqual(row["question_renames"], [{**normalized[0], "original": "문서시작"}])
        result = self.settle()
        self.assertEqual(result["state"], "running", result)             # not none(schema-invalid)
        decision = self.record()["decision"]
        self.assertEqual(decision["approvals"]["given"][0]["question"], "full-run-leg0")
        self.assertTrue(decision["approvals"]["given"][0]["accepted"])
        self.assertTrue(all("문서시작" in row["source"] for row in decision["proposals"]), decision["proposals"])

    def test_a164_10_declining_the_approval_is_a_valid_answer_that_starts_nothing(self):
        self.lab(approval_choice=1)
        NoneEndingTest.assert_none(self, "approval-missing:full-run")
        given = self.record()["decision"]["approvals"] if False else None
        self.assertEqual(self.record()["decision"]["reason"], "approval-missing:full-run")

    def test_an_approving_option_that_is_second_starts_the_leg_when_chosen(self):
        self.lab(labels=("아니요, 나중에", "예, 지금 시작"), approves=1, approval_choice=1)
        result = self.settle()
        self.assertEqual(result["state"], "running", result)
        given = self.record()["decision"]["approvals"]["given"]
        self.assertEqual([(row["label"], row["accepted"]) for row in given], [("예, 지금 시작", True)])
        self.assertEqual(len(self.leg_routes()), 1)

    def test_a_declining_option_that_is_first_does_not_approve_when_chosen(self):
        self.lab(labels=("아니요, 나중에", "예, 지금 시작"), approves=1, approval_choice=0)
        NoneEndingTest.assert_none(self, "approval-missing:full-run")
        self.assertEqual(self.record()["decision"]["reason"], "approval-missing:full-run")
        self.assertEqual(self.leg_calls, [])

    def test_a_question_with_no_marked_option_or_two_marked_options_starts_nothing(self):
        for label, marks in (("none marked", None), ("both marked", "both")):
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                self.lab(approves=marks)
                if marks == "both":
                    for option in self.interview["questions"][1]["options"]:
                        option["approves"] = True
                self.assertTrue(any("approves" in e for e in FI.validate(self.interview)))
                NoneEndingTest.assert_none(self, "approval-missing:full-run")
                self.assertEqual(self.leg_calls, [])

    def test_a_supervisor_yes_starts_a_full_run_and_holds_a_preview_for_the_person(self):
        self.lab()
        self.answers["actor_kind"] = "supervisor"
        self.assertEqual(self.settle()["state"], "running")
        given, = self.record()["decision"]["approvals"]["given"]
        self.assertEqual((given["key"], given["accepted"]), ("full-run", True))
        route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        self.assertEqual(route["entry_execution_scope"], "complete")
        self.tearDown()
        self.setUp()
        approvals = [{"key": "preview", "leg": 0, "question": "route"}]
        refine = {"capability": "autopilot-refine", "shape": "solo", "why": "preview and refine"}
        self.set_briefs(refine, refine, approvals=approvals)
        self.set_interview({"legs": [refine], "entry_approvals": approvals})
        self.answers["actor_kind"] = "supervisor"
        self.assertEqual(self.settle()["state"], "running")
        given, = self.record()["decision"]["approvals"]["given"]
        self.assertEqual((given["key"], given["accepted"], given["held_for_person"]), ("preview", False, True))
        route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        self.assertNotIn("entry_execution_scope", route)                 # the preview keeps its own gate
        self.assertTrue("preview-disposition" in route.get("human_gates", []) or any(
            "preview-disposition" in node.get("inline_human_gates", []) for node in route["nodes"]), route)
        task = self.leg_calls[0][self.leg_calls[0].index("--prompt-text") + 1]
        self.assertIn("(autopilot-refine:transaction): held for the person at its own gate", task)

    def test_a_leg_with_an_approval_part_and_no_approval_asked_ends_as_none(self):
        self.lab(approval=False)
        NoneEndingTest.assert_none(self, "approval-missing:full-run")

    def test_an_approval_for_a_later_leg_does_not_unlock_the_first_leg(self):
        approvals = [{"key": "full-run", "leg": 1, "question": "run-ok"}]
        self.set_briefs([DIRECT, LAB_SETUP], [DIRECT, LAB_SETUP], approvals=approvals)
        self.set_interview({"legs": [DIRECT, LAB_SETUP], "entry_approvals": approvals},
                           extra_questions=[question("run-ok", labels=("예", "아니요"), approves=0)])
        result = self.settle()                     # leg 0 is direct: no approval part, so it starts
        self.assertEqual(result["state"], "inline", result)
        given = self.record()["decision"]["approvals"]["given"]
        self.assertEqual([(row["leg"], row["accepted"]) for row in given], [(1, True)])

    def test_the_intent_shows_the_approval_with_the_parts_the_user_was_shown(self):
        self.lab()
        interview, answers = self.interview, self.answers
        scope = W._approval_scope(interview, answers)
        self.assertEqual(scope, {("full-run", 0): ["autopilot-lab:full-run"]})
        text = FI.render_intent(interview, answers, now="2026-10-01", approval_scope=scope)
        self.assertIn("## Route", text)
        self.assertIn("- full-run for leg 0 (autopilot-lab:full-run) — question `run-ok`: approved", text)
        self.assertEqual(text, FI.render_intent(interview, answers, now="2026-10-01", approval_scope=scope))
        self.assertIn("(starts now)", text)
        answers["answers"]["run-ok"]["choice"] = 1
        self.assertIn("question `run-ok`: declined", FI.render_intent(interview, answers, now="2026-10-01", approval_scope=scope))


class RuntimeBuiltInterviewTest(StartBase):
    """The runtime builds the route question and the start-approval questions from the validated
    proposals; the session only words them, and the marks become `route_proposals` on submission."""

    def built(self):
        root, record, output = W._framed_cycle(self.route)
        return W._interview_questions(W._proposal_rows(self.route, self.jobs, root, record, output))

    def worded(self, questions, *extra):
        for number, item in enumerate(questions):
            item.update(topic=f"topic {number}", question=f"Question {number}?", why="Only you can say.")
            for at, option in enumerate(item["options"]):
                option.update(label=f"Option {at}", means=f"Choosing option {at}.")
        return {"schema": FI.SCHEMA, "route_id": self.route["route_id"], "round": 1, "summary": "-",
                "understanding": "Do the work the request names.",
                "brief": {"problem": "p", "outcome": "o", "affected": "a", "constraints": "c", "open": ""},
                "questions": questions + list(extra)}

    def submit(self, interview, choices, *, actor_kind="user"):
        derived, errors = W._marked_route_proposals(self.route, self.jobs, interview)
        self.assertEqual(errors, [])
        self.assertEqual(FI.validate(derived), [])
        self.interview = derived
        self.answers = {"schema": FI.ANSWERS_SCHEMA, "route_id": self.route["route_id"], "round": 1,
                        "actor_kind": actor_kind, "understanding_confirmed": True, "correction": "",
                        "answers": {qid: {"choice": choice, "note": ""} for qid, choice in choices.items()}}
        return derived

    def test_equal_proposals_get_one_yes_no_route_question_marked_with_the_first_brief(self):
        questions = self.built()
        self.assertEqual([(q["id"], q["kind"]) for q in questions], [(FI.ROUTE_QUESTION_ID, "yes-no")])
        self.assertEqual([o.get(FI.PROPOSAL_MARK) for o in questions[0]["options"]], ["frame", None])
        self.assertTrue(all(q["question"] == "" and q["why"] == "" for q in questions))   # wording is the session's

    def test_same_graph_distinct_completion_selects_and_replays_the_marked_brief(self):
        first = {**DIRECT, "done_when": ["first result"], "verify": "check first"}
        second = {**DIRECT, "done_when": ["second result"], "verify": "check second",
                  "hands_over": ["second report"]}
        self.set_briefs(first, second)
        questions = self.built()
        self.assertEqual(questions[0]["kind"], "choice")
        interview = self.submit(self.worded(questions), {FI.ROUTE_QUESTION_ID: 1})
        rows = W._proposal_rows(self.route, self.jobs, *W._framed_cycle(self.route))
        options = interview["route_proposals"]["by_option"]
        for ordered in (rows, list(reversed(rows))):
            for index, node in enumerate(F.FRAME_IDS):
                label = f"Option {index}"
                self.assertEqual(W._selected_proposal_row(ordered, interview, label, options[label])["node"], node)
        self.assertIsNone(W._selected_proposal_row(rows, interview, "Option 1",
                                                  {**options["Option 1"], "execution_scope": "report"}))
        self.assertEqual(self.settle()["state"], "inline")
        record = self.record()
        self.assertEqual(record["decision"]["proposal"]["legs"][0]["verify"], "check second")
        selected = [row for row in record["decision"]["proposals"] if row.get("selected")]
        self.assertEqual([row["node"] for row in selected], ["frame-alternative"])
        route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        plan = RP.leg_plan(route)
        self.assertTrue(plan["adopted_brief"].endswith("shards/frame-alternative/direction-brief.md"))
        self.assertEqual(plan["leg"]["hands_over"], ["second report"])
        self.settle()
        self.assertEqual(self.record()["digest"], record["digest"])
        self.assertEqual(len(self.leg_routes()), 1)

    def test_legacy_sparse_same_graph_choice_does_not_guess_between_distinct_plans(self):
        self.set_briefs({**DIRECT, "verify": "check first"}, {**DIRECT, "verify": "check second"})
        self.set_interview({"legs": [DIRECT]})
        self.settle()
        self.assertEqual(self.record()["decision"]["selected"], RP.NONE)
        self.assertEqual(self.record()["decision"]["reason"], "proposal-not-verified")

    def test_different_proposals_get_one_choice_per_brief_and_each_selects_its_own_route(self):
        for choice, expected in ((0, "inline"), (1, "running")):
            with self.subTest(choice=choice):
                self.tearDown()
                self.setUp()
                self.set_briefs(DIRECT, CODE_STAGED)
                questions = self.built()
                self.assertEqual(questions[0]["kind"], "choice")
                self.assertEqual([o[FI.PROPOSAL_MARK] for o in questions[0]["options"]], F.FRAME_IDS)
                derived = self.submit(self.worded(questions), {FI.ROUTE_QUESTION_ID: choice})
                self.assertEqual(sorted(derived["route_proposals"]["by_option"]), ["Option 0", "Option 1"])
                result = self.settle()
                self.assertEqual(result["state"], expected, result)
                self.assertEqual(self.record()["decision"]["selected"], f"Option {choice}")

    def test_a_start_approval_gets_its_own_question_and_a_yes_starts_the_leg(self):
        self.set_briefs(LAB_SETUP, LAB_SETUP)                    # the briefs name no approval question
        questions = self.built()
        self.assertEqual([q["id"] for q in questions], [FI.ROUTE_QUESTION_ID, "full-run-leg0"])
        self.assertEqual([o.get("approves") for o in questions[1]["options"]], [True, None])
        derived = self.submit(self.worded(questions), {FI.ROUTE_QUESTION_ID: 0, "full-run-leg0": 0})
        self.assertEqual(derived["route_proposals"]["by_option"]["Option 0"]["entry_approvals"],
                         [{"key": "full-run", "leg": 0, "question": "full-run-leg0"}])
        result = self.settle()
        self.assertEqual(result["state"], "running", result)
        given = self.record()["decision"]["approvals"]["given"]
        self.assertEqual([(row["question"], row["accepted"]) for row in given], [("full-run-leg0", True)])

    def test_a_later_legs_approval_question_may_be_left_out_and_that_leg_keeps_its_gate(self):
        self.set_briefs([DIRECT, LAB_SETUP], [DIRECT, LAB_SETUP])
        questions = self.built()
        self.assertEqual([q["id"] for q in questions], [FI.ROUTE_QUESTION_ID, "full-run-leg1"])
        derived = self.submit(self.worded(questions[:1]), {FI.ROUTE_QUESTION_ID: 0})
        self.assertEqual(derived["route_proposals"]["by_option"]["Option 0"]["entry_approvals"], [])
        self.assertEqual(self.settle()["state"], "inline")
        self.assertEqual(self.record()["decision"]["approvals"]["given"], [])

    def test_marks_that_name_no_valid_proposal_or_sit_on_two_questions_are_reported(self):
        self.set_briefs(DIRECT, "## 8. 경로 조립 제안\n\nnone\n")
        questions = self.built()
        questions[0]["options"][1][FI.PROPOSAL_MARK] = "frame-alternative"
        _, errors = W._marked_route_proposals(self.route, self.jobs, self.worded(questions))
        self.assertEqual(errors, [f"{FI.ROUTE_QUESTION_ID}.options[1].proposal: no valid proposal from 'frame-alternative'"])
        twice = self.worded(self.built(), dict(question("again"), options=[
            {"label": "a", "means": "a", FI.PROPOSAL_MARK: "frame"}, {"label": "b", "means": "b"}]))
        self.assertEqual(W._marked_route_proposals(self.route, self.jobs, twice)[1],
                         ["questions: proposal marks belong to one route question"])

    def test_an_interview_that_maps_its_own_proposals_or_has_no_marks_is_unchanged(self):
        own = copy.deepcopy(self.interview)
        self.assertEqual(W._marked_route_proposals(self.route, self.jobs, own), (own, []))
        plain = self.worded([question("scope")])
        self.assertEqual(W._marked_route_proposals(self.route, self.jobs, plain), (plain, []))


class OneLegFramedTest(StartBase):
    """Explicit simple quick requests keep one deep leg and follow the same decision."""
    FRAME_INTENSITY = "quick"

    def test_one_leg_reads_one_brief_and_its_proposal_starts_the_first_leg(self):
        self.assertEqual(RP.frame_legs(self.route), ("frame",))
        root, record, output = W._framed_cycle(self.route)
        rows = W._proposal_rows(self.route, self.jobs, root, record, output)
        self.assertEqual([row["node"] for row in rows], ["frame"])
        route_question, = W._interview_questions(rows)
        self.assertEqual((route_question["kind"], [o.get(FI.PROPOSAL_MARK) for o in route_question["options"]]),
                         ("yes-no", ["frame", None]))
        result = self.settle()
        self.assertEqual(result["state"], "inline", result)
        decision = self.record()["decision"]
        self.assertEqual([row["node"] for row in decision["briefs"]], ["frame"])
        self.assertEqual([row["node"] for row in decision["proposals"]], ["frame"])
        self.assertEqual(len(self.leg_routes()), 1)

    def test_a_none_ending_names_only_the_one_leg(self):
        del self.interview["route_proposals"]
        NoneEndingTest.assert_none(self, "proposal-not-read")
        self.assertEqual([row["node"] for row in self.record()["decision"]["proposals"]], ["frame"])


class LegacyFramedStartTest(StartBase):
    """Starting a basis-free historical route uses its sealed frame node count."""

    run_fake = F.FramedStartTest.run_fake

    def start(self, **kw):
        return W.start_work(self.route, self.path, self.jobs, run=self.run_fake, **kw)

    def start_legacy(self, intensity, expected_nodes):
        route = F.legacy_framed_route(self, intensity)
        self.route = R.verify_route(route, R.ROOT)
        self.path = Path(L.admit_runtime_route(self.root, self.route).route_file)
        self.calls = []
        with mock.patch.object(W, "join_selected_attempts", return_value={"state": "timeout", "children": []}):
            result = self.start()
        self.assertEqual(result["state"], "preparing", result)
        launched = [command[command.index("--route-node") + 1] for command in self.calls]
        self.assertEqual(launched, expected_nodes)
        self.assertEqual(len(self.calls), len(expected_nodes))

    def test_basis_free_historical_one_leg_route_starts_only_frame(self):
        self.start_legacy("quick", ["frame"])

    def test_basis_free_historical_two_leg_route_starts_both_frames(self):
        self.start_legacy("strong", F.FRAME_IDS)


class FrameFrictionContinuationTest(StartBase):
    def readiness(self, frame_route, jobs):
        return {"tuples": [{**T.nested(parent, child), "checked_worktree": frame_route["cwd"]}
                           for parent in ("claude", "codex", "opencode")
                           for child in ("claude", "codex", "opencode")],
                "candidates": T.registered_headless()["candidates"]}

    def new_repository_frame(self, *, existing=False, contents=False):
        self.parent = self.root.parent / "new-project-parent"
        self.parent.mkdir()
        self.destination = self.parent / "new-project"
        if existing:
            self.destination.mkdir()
            if contents:
                (self.destination / "keep.txt").write_text("user data")
        task = f"Create a new local git repository at {self.destination}\nImplement the requested tool."
        old_path = self.path
        self.route, self.path = self.admitted(cwd=str(self.parent),
            dispatch_evidence={"tuples": [{**T.nested("claude", "codex"), "checked_worktree": str(self.parent)}]},
            work_request={"text": task, "owner_harness": None})
        old_path.unlink()  # replace only this test fixture's initial dummy frame
        self.output = self.begin_cycle(self.path)
        self.write_frame_outputs(self.output)
        self.leg = {"capability": "autopilot-code", "shape": "solo", "cwd": str(self.destination)}
        self.set_briefs(self.leg, self.leg)
        self.set_interview({"legs": [self.leg]})

    def test_approved_absent_repository_starts_in_its_destination_and_records_creator(self):
        self.new_repository_frame()
        rows = W._proposal_rows(self.route, self.jobs, *W._framed_cycle(self.route))
        self.assertEqual(rows[0]["repository_preparation"][0]["state"], "create-after-approval")
        self.assertLessEqual(len(W._repository_notice(rows)), 2)
        self.assertIsNone(W._automatic_direction(self.route, rows, self.output))
        self.assertFalse(self.destination.exists())
        receipt = self.settle()
        self.assertTrue(receipt["owner_started"], receipt)
        record = self.record()
        created = record["first_leg"]["repository_created"]
        self.assertEqual(created["path"], str(self.destination))
        self.assertTrue(created["at"])
        self.assertTrue((self.destination / ".git").is_dir())
        leg = json.loads(self.leg_routes()[0].read_text())
        self.assertEqual(leg["cwd"], str(self.destination))
        self.assertIn("Hearting created " + str(self.destination), leg["work_request"]["text"])
        self.assertIn(created["at"], leg["work_request"]["text"])
        head = subprocess.check_output(["git", "-C", str(self.destination), "rev-parse", "HEAD"], text=True).strip()
        self.assertEqual(head, record["first_leg"]["repository_baseline"]["commit"])
        self.assertEqual(len(self.leg_routes()), 1)
        self.settle()
        self.assertEqual(len(self.leg_routes()), 1)

    def test_existing_empty_or_populated_folder_is_untouched_and_uses_existing_choices(self):
        self.new_repository_frame(existing=True, contents=True)
        rows = W._proposal_rows(self.route, self.jobs, *W._framed_cycle(self.route))
        self.assertEqual(rows[0]["repository_preparation"][0]["state"], "manual")
        self.assertEqual(len(W._interview_questions(rows)), 1)
        receipt = self.settle()
        self.assertEqual(receipt["reason"], "repository-preparation-pending")
        self.assertEqual(sorted(p.name for p in self.destination.iterdir()), ["keep.txt"])
        self.assertEqual((self.destination / "keep.txt").read_text(), "user data")
        (self.destination / "keep.txt").unlink()
        self.settle()
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_explicit_new_repository_destination_fills_an_omitted_first_leg_cwd(self):
        self.new_repository_frame()
        self.leg.pop("cwd")
        self.set_briefs(self.leg, self.leg)
        rows = W._proposal_rows(self.route, self.jobs, *W._framed_cycle(self.route))
        self.assertEqual(rows[0]["proposal"]["legs"][0]["cwd"], str(self.destination))
        self.set_interview(rows[0]["proposal"])
        self.assertTrue(self.settle()["owner_started"])
        leg = json.loads(self.leg_routes()[0].read_text())
        self.assertEqual(leg["cwd"], str(self.destination))

    def test_interrupted_baseline_binding_resumes_the_same_repository_without_reinitializing(self):
        self.new_repository_frame()
        real_run = subprocess.run
        def fail_ref(argv, **kwargs):
            if argv[0] == "git" and "update-ref" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "temporary ref failure")
            return real_run(argv, **kwargs)
        with mock.patch.object(subprocess, "run", side_effect=fail_ref):
            self.assertEqual(self.settle()["reason"], "repository-preparation-pending")
        created = dict(self.record()["first_leg"]["repository_created"])
        baseline = dict(self.record()["first_leg"]["repository_baseline"])
        self.assertTrue(self.settle()["owner_started"])
        self.assertEqual(self.record()["first_leg"]["repository_created"], created)
        self.assertEqual(self.record()["first_leg"]["repository_baseline"], baseline)

    def test_public_correct_retains_frame_input_and_redirects_after_owner_start(self):
        import dispatch_owner_input as inputs
        condition = self.root.parent / "condition.txt"
        condition.write_text("Use local sources only")
        out = io.StringIO()
        argv = ["capability-route.py", "correct", "--attempt-id", str(self.path), "--jobs", str(self.jobs),
                "--message-file", str(condition)]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
            self.assertEqual(R.main(), 0)
        self.assertEqual(json.loads(out.getvalue())["state"], "frame-stored")
        self.set_briefs({"capability": "autopilot-code", "shape": "solo"},
                        {"capability": "autopilot-code", "shape": "solo"})
        self.set_interview({"legs": [{"capability": "autopilot-code", "shape": "solo"}]})
        receipt = self.settle()
        redirected = inputs.frame_input(self.route, "later condition", jobs=self.jobs)
        self.assertEqual(redirected, {"redirect_owner": receipt["owner_attempt_id"]})

    def test_public_correct_reaches_the_owner_of_an_archived_first_leg(self):
        """Its rows moved to the registry archive: the text goes to that owner, not back to the frame."""
        import dispatch_owner_input as inputs
        import dispatch_registry_archive as ARCHIVE
        self.set_briefs({"capability": "autopilot-code", "shape": "solo"},
                        {"capability": "autopilot-code", "shape": "solo"})
        self.set_interview({"legs": [{"capability": "autopilot-code", "shape": "solo"}]})
        owner = self.settle()["owner_attempt_id"]
        ARCHIVE._archive(self.jobs.parent, self.jobs, self.registry_rows(), 1)
        self.jobs.write_text("")
        condition = self.root.parent / "condition.txt"
        condition.write_text("later condition")
        argv = ["capability-route.py", "correct", "--attempt-id", str(self.path), "--jobs", str(self.jobs),
                "--message-file", str(condition)]
        kept = self.root / ".runtime/framed-decision" / (self.route["route_id"] + ".corrections.json")

        def correct():
            out = io.StringIO()
            with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out), \
                    mock.patch.object(inputs, "submit", return_value={"state": "fixture-queued"}) as submit, \
                    mock.patch.object(inputs, "blocked_owner_answers", return_value=False):
                code = R.main()
            return code, json.loads(out.getvalue().splitlines()[0]), submit
        segment, = (self.jobs.parent / "archive").glob("registry-*/rows.jsonl")
        rows = segment.read_bytes()
        segment.unlink()
        segment.mkdir()                                  # reading it is an OSError: the owner is unknown
        code, result, submit = correct()
        self.assertEqual((code, result["state"], result["reason"]),
                         (69, "not-admitted", "registry-archive-unreadable"))
        submit.assert_not_called()
        segment.rmdir()
        segment.write_bytes(rows)
        code, result, submit = correct()
        self.assertEqual((code, result["state"]), (0, "fixture-queued"), result)
        self.assertEqual(submit.call_args.args[1:3], (owner, "later condition"))
        self.assertFalse(kept.exists())                  # never kept on the frame

    def test_new_repository_in_a_quoted_parser_example_is_not_creation_authority(self):
        route = {"cwd": "/workspace", "work_request": {"text":
            "Fix parsing of the phrase new git repository /tmp/example.\n"
            "```text\nCreate a new git repository /tmp/quoted\n```"}}
        self.assertIsNone(RP.requested_repository(route))

    def test_replaced_git_directory_is_preserved_on_preparation_retry(self):
        self.new_repository_frame()
        real_run = subprocess.run
        def fail_ref(argv, **kwargs):
            if argv[0] == "git" and "update-ref" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "temporary ref failure")
            return real_run(argv, **kwargs)
        with mock.patch.object(subprocess, "run", side_effect=fail_ref):
            self.assertEqual(self.settle()["reason"], "repository-preparation-pending")
        (self.destination / ".git").rename(self.parent / "created-git")
        foreign = self.parent / "foreign"
        subprocess.run(["git", "init", "--quiet", str(foreign)], check=True)
        before = (foreign / ".git/config").read_bytes()
        (self.destination / ".git").symlink_to(foreign / ".git", target_is_directory=True)
        receipt = self.settle()
        self.assertEqual(receipt["reason"], "repository-preparation-pending")
        self.assertIn("Git directory was replaced", receipt["detail"])
        self.assertEqual((foreign / ".git/config").read_bytes(), before)
        self.assertFalse((foreign / ".git/refs/heads/master").exists())

    def test_frame_conditions_are_deduplicated_and_reach_interview_owner_and_existing_fleet_detail(self):
        import dispatch_owner_input as inputs
        import work_intent
        from types import SimpleNamespace
        from fleet import details
        basic = SimpleNamespace(sessions=[], jobs=[], resources=[], node_evidence={self.route["route_id"]: {
            "frame": {"route_file": str(self.path)}}})
        before = details.state_key(basic)
        original = self.path.read_bytes()
        first = inputs.frame_input(self.route, "Use local sources only", "local-only")
        again = inputs.frame_input(self.route, "Use local sources only", "local-only")
        self.assertEqual((first["retained_corrections"], again["duplicate"]), (1, True))
        self.assertNotEqual(details.state_key(basic), before)
        template = W.frame_interview_step(self.route, self.path, self.jobs)
        self.assertIn("Use local sources only", template["interview_template"]["brief"]["constraints"])
        self.settle()
        leg = json.loads(self.leg_routes()[0].read_text())
        self.assertIn("Use local sources only", leg["work_request"]["text"])
        self.assertIn("Use local sources only", work_intent.prompt_block(leg))
        from fleet import route as fleet_route
        from fleet.explorer.live import _node_detail
        view = fleet_route.with_frame_corrections({"nodes": [{"id": "frame", "state": "failed",
                                                  "note": "dead-worker-blocked"}]}, self.route)
        self.assertIn("correct 1건", view["nodes"][0]["says"])
        self.assertEqual(view["nodes"][0]["note"], "dead-worker-blocked")
        self.assertIn("Use local sources only", _node_detail(view["nodes"][0], 0)["says"])
        self.assertEqual(self.path.read_bytes(), original)

    def test_explicit_output_conflicts_warn_without_rejecting_or_confusing_relative_paths(self):
        question = {"brief": {"outcome": "Write output/report.md"}, "questions": [],
            "route_proposals": {"by_option": {"go": {"legs": [{"done_when": [
                {"text": "Report exists", "check": "test -f reports/report.md"}]}]}}}}
        warnings = FI.path_conflicts(question, "/workspace")
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["done_when_path"], "/workspace/reports/report.md")
        question["brief"]["outcome"] = "Write ./reports/report.md"
        self.assertEqual(FI.path_conflicts(question, "/workspace"), [])
        question["brief"]["outcome"] = "Write another file"
        self.assertEqual(FI.path_conflicts(question, "/workspace"), [])
        question["brief"]["outcome"] = "Copy old/report.md to reports/report.md"
        self.assertEqual(FI.path_conflicts(question, "/workspace"), [])


class CatalogueInputTest(F.FramedBase):
    @staticmethod
    def expand(catalogue):
        return [{**recipe, "borrowable": [catalogue["borrowable_parts"][key] for key in recipe["borrowable"]]}
                for recipe in catalogue["recipes"]]

    @staticmethod
    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def test_a_frame_leg_hears_a_strength_above_standard_that_was_named_for_the_work(self):
        """It stood only in the route's record: the frame proposed `standard` for work asked for at `thorough`."""
        for named in ("strong", "thorough", "adversarial"):
            with self.subTest(named=named):
                route = self.compose(intensity=named)
                self.assertEqual(route["effective_intensity"], "standard")
                self.assertIn(f"\n- intensity: {named} (named for the work, not for this frame", W.frame_task_text(route))
        for named in (None, "quick", "standard"):           # there it says how many frame legs run
            with self.subTest(named=named):
                self.assertIn("## Routing hints (suggestions, never orders)\n\n- none\n", W.frame_task_text(self.compose(intensity=named)))

    def test_a_frame_leg_gets_the_request_the_hints_and_the_full_catalogue_from_the_same_source_as_stages(self):
        route = self.compose(capability="autopilot-spec", graph="plan,execute",
                             work_request={"text": "Make the thing", "owner_harness": None})
        with mock.patch("subprocess.run", side_effect=AssertionError("the catalogue is never read back from CLI text")):
            text = W.frame_task_text(route)
        self.assertTrue(text.startswith("Make the thing\n"))
        self.assertIn("- capability: autopilot-spec", text)
        self.assertIn("- graph: plan,execute", text)
        block = text.split("```json\n", 1)[1].split("\n```", 1)[0]
        registry = R.TOPO.load_registry()
        expected = [R.stages_block(registry, r) for r in registry["recipes"]
                    if r["capability"] not in R.TOPO.COMPILER_INTERNAL_CAPABILITIES]
        catalogue = json.loads(block)
        expanded = self.expand(catalogue)
        self.assertEqual(expanded, expected)
        self.assertEqual(self.canonical(expanded), self.canonical(expected))
        self.assertLess(len(block.encode("utf-8")), len(self.canonical(expected)))
        self.assertIn("ordered borrowable keys are its allow-list", text)
        code = next(b for b in expanded if b["capability"] == "autopilot-code")
        borrowed = {row["part"]: row for row in code["borrowable"]}
        self.assertEqual(borrowed["autopilot-lab:full-run"]["start_approval"], "full-run")
        self.assertIsNone(borrowed["autopilot-lab:host-run"]["start_approval"])
        self.assertTrue(all(row["part"] != "autopilot-code:execute"
                            for recipe in expanded for row in recipe["borrowable"]))
        draft = next(b for b in expanded if b["capability"] == "autopilot-draft")
        own_review = next(row for row in draft["nodes"] if row["part"] == "autopilot-draft:quality-review")
        self.assertNotEqual(own_review, borrowed["autopilot-draft:quality-review"])
        self.assertIn("autopilot-lab", block)
        self.assertIn('"start_approval":"full-run"', block)
        self.assertNotIn("route-frame", block)
        self.assertNotIn('"capability":"unit"', block)
        self.assertIn("do not read another leg's brief", text)
        self.assertEqual(text, W.frame_task_text(route))

    def test_conflicting_definitions_reserve_real_ids_and_reuse_variants_in_order(self):
        first = {"part": "가:x", "values": [1, 2], "start_approval": None}
        variant = {"part": "가:x", "values": [2, 1], "start_approval": "승인"}
        real_suffix = {"part": "가:x#2", "values": []}
        blocks = [{"name": "one", "nodes": [first], "borrowable": [first, variant, real_suffix, variant]},
                  {"name": "empty", "nodes": [], "borrowable": []},
                  {"name": "two", "nodes": [], "borrowable": [variant, first]}]
        before = copy.deepcopy(blocks)
        catalogue = W._frame_catalogue(blocks)
        self.assertEqual([r["borrowable"] for r in catalogue["recipes"]],
                         [["가:x", "가:x#3", "가:x#2", "가:x#3"], [], ["가:x#3", "가:x"]])
        self.assertEqual(self.canonical(self.expand(catalogue)), self.canonical(before))
        self.assertEqual(blocks, before)

    def test_old_and_new_first_prompt_bytes_survive_interrupted_launch_and_reentry(self):
        for old in (True, False):
            with self.subTest(old=old):
                route, path = self.admitted(slug="prompt-old" if old else "prompt-new")
                text = W.frame_task_text(route)
                if old:
                    catalogue = json.loads(text.split("```json\n", 1)[1].split("\n```", 1)[0])
                    encoded = self.canonical(self.expand(catalogue)).decode("utf-8")
                    text = text.replace(self.canonical(catalogue).decode("utf-8"), encoded)
                    text = text.replace("Each recipe's ordered borrowable keys are its allow-list: resolve them in borrowable_parts and use each row's part in the graph.\n", "")
                prompt_path = W._decision_home(route["artifact_root"]) / f"{route['route_id']}.frame-prompt.md"
                if old:
                    prompt_path.parent.mkdir(parents=True, exist_ok=True)
                    prompt_path.write_bytes(text.encode("utf-8"))
                else:
                    self.assertEqual(W._frame_prompt_file(route), prompt_path)
                before = prompt_path.read_bytes()
                self.assertEqual(before, text.encode("utf-8"))
                digest = hashlib.sha256(before).hexdigest()
                commands = []
                for node in (F.FRAME_IDS[0], F.FRAME_IDS[1], F.FRAME_IDS[0]):
                    W._start(route, path, self.jobs, node, None,
                             lambda command, **kw: commands.append(command) or subprocess.CompletedProcess(command, 1, "", "interrupted"))
                self.assertEqual([Path(c[c.index("--prompt-file") + 1]) for c in commands], [prompt_path] * 3)
                self.assertEqual(prompt_path.read_bytes(), before)
                self.assertEqual(hashlib.sha256(prompt_path.read_bytes()).hexdigest(), digest)

    def test_recipe_internal_and_quick_frames_get_the_same_unit_prompt_and_catalogue(self):
        for shape, graph in (("staged", None), ("solo", None)):
            # A recipe's own frame pair: as a preset compile seals it (and compose did before decided shapes).
            with self.subTest(shape), patch_split(R, "DECIDED_SHAPES", ()):
                route = R.compose_route(
                    capability="autopilot-code", capability_mode=None, shape=shape, graph=graph, slug="frames",
                    cwd=R.ROOT, artifact_root=self.root, spec_read="fixture", campaign_key="k",
                    dispatch_evidence={"tuples": [T.nested("claude", "codex")]},
                    registered_headless_evidence=T.registered_headless(),
                    work_request={"text": "Fix it", "owner_harness": None})
                path = Path(L.admit_runtime_route(self.root, route).route_file)
                seen = []

                def run(command, **kw):
                    seen.append(command)
                    return subprocess.CompletedProcess(command, 1, "", "")
                W._start(route, path, self.jobs, "frame", None, run)
                command = seen[0]
                self.assertNotIn("--prompt-text", command)
                prompt = Path(command[command.index("--prompt-file") + 1]).read_text(encoding="utf-8")
                self.assertTrue(prompt.startswith("Fix it\n"))
                self.assertIn("## Part catalogue", prompt)
                self.assertEqual(route["nodes"][0]["unit"], "plan/frame")
        owner = []
        W._start(route, path, self.jobs, "owner", None, lambda command, **kw: owner.append(command) or subprocess.CompletedProcess(command, 1, "", ""))
        self.assertIn("--prompt-text", owner[0])                      # an owner still gets the request itself

    def test_both_legs_read_one_file_so_neither_sees_the_other(self):
        route, path = self.admitted()
        commands = []
        for node in F.FRAME_IDS:
            W._start(route, path, self.jobs, node, None, lambda command, **kw: commands.append(command) or subprocess.CompletedProcess(command, 1, "", ""))
        files = {c[c.index("--prompt-file") + 1] for c in commands}
        self.assertEqual(len(files), 1)
        self.assertIn("do not read another leg's brief", Path(files.pop()).read_text())


class ReviewStartTest(F.FramedStartTest):
    """`needs-interview` for a framed route carries the two validated proposals as information."""

    def test_the_interview_step_gets_both_proposals_their_equality_and_the_downgrade_place(self):
        self.start()
        self.ready = True
        self.steps = [{"state": "needs-interview", "required_action": "prepare-frame-question", "next_step": "go"}]
        output = Path(P.list_cycle_records(self.root)[0]["cycle_id"]) and None
        record = P.list_cycle_records(self.root)[0]
        cycle = P.cycle_dir(self.root, record["campaign_id"], record["cycle_id"], record) / "artifacts"
        (cycle / "shards/frame-alternative").mkdir(parents=True, exist_ok=True)
        (cycle / "shards/frame").mkdir(parents=True, exist_ok=True)
        (cycle / "shards/frame/direction-brief.md").write_text(brief([DIRECT]), encoding="utf-8")
        (cycle / "shards/frame-alternative/direction-brief.md").write_text("## 8. 경로 조립 제안\n\nnone\n", encoding="utf-8")
        with mock.patch.object(R, "proposal_readiness", side_effect=AssertionError("a direct leg needs no probe")):
            W._ROUTE_MODULE = R
            self.addCleanup(setattr, W, "_ROUTE_MODULE", None)
            result = self.start()
        self.assertEqual(result["state"], "needs-interview")
        review = result["route_proposal_review"]
        self.assertEqual([row["node"] for row in review["proposals"]], F.FRAME_IDS)
        first, second = review["proposals"]
        self.assertEqual((first["reason"], first["display"]), ("valid", "proposal"))
        self.assertEqual(first["legs"][0]["shape"], "direct")
        self.assertEqual((second["proposal"], second["reason"], second["display"]),
                         (None, "block-missing", "proposal:none(block-missing)"))
        self.assertEqual((review["equal"], review["wording_differs"]), (False, False))
        self.assertIn("frame_downgrade", review)
        self.assertIsNone(review["frame_downgrade"])                  # nothing ran lower
        self.assertIn("\"proposal\" and \"approves\" marks", result["next_step"])
        route_question, = result["interview_template"]["questions"]      # only the valid brief is offered
        self.assertEqual([o.get(FI.PROPOSAL_MARK) for o in route_question["options"]], ["frame", None])
        self.assertEqual(result["frame_interview"]["route_proposal_review"], review)
        self.assertEqual(len(self.calls), 2)                          # nothing launched to learn this

    def test_a_frame_leg_retried_one_profile_lower_is_named_in_the_result_and_the_review(self):
        self.start()
        self.ready = True
        self.steps = [{"state": "needs-interview", "required_action": "prepare-frame-question", "next_step": "go"}]
        record = P.list_cycle_records(self.root)[0]
        cycle = P.cycle_dir(self.root, record["campaign_id"], record["cycle_id"], record) / "artifacts"
        for node in F.FRAME_IDS:
            (cycle / "shards" / node).mkdir(parents=True, exist_ok=True)
            (cycle / "shards" / node / "direction-brief.md").write_text(brief([DIRECT]), encoding="utf-8")
        summary = [{"node": "frame", "original_profile": "top", "actual_profile": "deep", "cause": "capacity",
                    "attempt_id": "att-replacement", "original_attempt_id": "att-source"}]
        W._ROUTE_MODULE = R
        self.addCleanup(setattr, W, "_ROUTE_MODULE", None)
        with mock.patch.object(W, "_frame_downgrade_summary", return_value=summary) as summarize:
            result = self.start()
        self.assertEqual(result["state"], "needs-interview")
        self.assertEqual(result["frame_downgrade"], summary)                       # the frame summary
        self.assertEqual(result["route_proposal_review"]["frame_downgrade"], summary)   # the interview result
        self.assertTrue(all(call.args[0]["route_id"] == result["route_id"] for call in summarize.call_args_list))
        self.ready = True
        with mock.patch.object(W, "_frame_downgrade_summary", return_value=None):
            quiet = self.start()
        self.assertNotIn("frame_downgrade", quiet)                                  # no downgrade, no key
        self.assertIsNone(quiet["route_proposal_review"]["frame_downgrade"])

    def test_a_failed_frame_never_lets_the_surviving_brief_decide(self):
        self.start()
        self.ready = True

        def one_failed(jobs, aid, **kw):
            from dispatch_completion_join import CurrentDeliveryState
            failed = aid.endswith(self.failed_suffix)
            return CurrentDeliveryState(marker=None if failed else {"artifact": "/b.md"}, marker_digest="" if failed else "sha256:m",
                                        row_revision="1", row_digest="sha256:r", status="done",
                                        verdict="FAIL" if failed else "PASS", quiescent=True, owned_children=0,
                                        advanced=False, completion_proven=not failed)
        self.failed_suffix = self.calls[1][self.calls[1].index("--attempt-id") + 1][-4:]
        with mock.patch.object(W, "current_delivery_state", side_effect=one_failed):
            result = self.start()
        self.assertEqual((result["state"], result["reason"]), ("needs-attention", "frame-outcome-needs-inspection"))
        self.assertFalse(R.outcome_path(self.path).exists())
        self.assertFalse(list(self.root.rglob("route-decision.json")))
        self.assertNotIn("route_proposal_review", result)


# Inherited tests belong to the framed-route suite; only this suite's own run here.
for _name in dir(F.FramedStartTest):
    if _name.startswith("test_") and _name not in ReviewStartTest.__dict__:
        setattr(ReviewStartTest, _name, None)


class AutomaticDirectionTest(StartBase):
    """Frame review asks only when the two legs diverge or leave a question; otherwise the runtime
    records the same interview with actor_kind automatic (WORKFLOW §0.4)."""

    def automatic(self):
        root, record, output = W._framed_cycle(self.route)
        return W._automatic_direction(self.route, W._proposal_rows(self.route, self.jobs, root, record, output), output)

    def test_compact_known_direction_uses_the_existing_interview_and_preserves_real_choices(self):
        text = (HERE / 'fixtures/frame-known-direction/compact.md').read_text()
        self.set_briefs(text, text)
        interview, answers = self.automatic()
        derived, errors = W._marked_route_proposals(self.route, self.jobs, interview)
        self.assertEqual(errors, [])
        self.assertEqual(FI.validate({**derived, 'summary': '-'}), [])
        self.assertEqual(FI.validate_answers(derived, answers), [])
        proposal = next(iter(derived['route_proposals']['by_option'].values()))
        self.assertEqual((proposal['legs'][0]['shape'], len(proposal['legs'])), ('solo', 1))
        self.assertIn('empty name keeps the unnamed greeting', interview['brief']['outcome'])
        self.assertIn('final answer', interview['brief']['outcome'])
        # An architectural choice still needs the person. The compact format
        # does not authorize ignoring questions or divergent route proposals.
        with_question = text.replace('None.', 'Should this become a public network service?')
        self.set_briefs(text, with_question)
        self.assertIsNone(self.automatic())
        self.set_briefs(text, full_brief([CODE_STAGED]))
        self.assertIsNone(self.automatic())

    def test_a_proposal_the_compile_cut_or_left_out_something_of_keeps_the_person_asked(self):
        self.set_briefs(full_brief([DIRECT]), full_brief([DIRECT]))
        self.assertIsNotNone(self.automatic())
        root, record, output = W._framed_cycle(self.route)
        rows = W._proposal_rows(self.route, self.jobs, root, record, output)
        rows[0]["read_notes"] = ["leg-invalid:1"]
        with mock.patch.object(W, "_proposal_rows", return_value=rows):
            self.assertIsNone(self.automatic())

    def test_a_harmless_read_note_does_not_keep_the_person_asked(self):
        self.set_briefs(full_brief([DIRECT]), full_brief([DIRECT]))
        self.assertIsNotNone(self.automatic())
        root, record, output = W._framed_cycle(self.route)
        rows = W._proposal_rows(self.route, self.jobs, root, record, output)
        for note in ("card-copy-kept", "kept:1", "blocks:2", "section-8-heading-missing"):
            with self.subTest(note=note):
                rows[0]["read_notes"] = [note]
                with mock.patch.object(W, "_proposal_rows", return_value=rows):
                    self.assertIsNotNone(self.automatic())

    def test_an_unknown_read_note_keeps_the_person_asked(self):
        self.set_briefs(full_brief([DIRECT]), full_brief([DIRECT]))
        self.assertIsNotNone(self.automatic())
        root, record, output = W._framed_cycle(self.route)
        rows = W._proposal_rows(self.route, self.jobs, root, record, output)
        rows[0]["read_notes"] = ["some-new-cut:1"]
        with mock.patch.object(W, "_proposal_rows", return_value=rows):
            self.assertIsNone(self.automatic())

    def test_equal_proposals_with_nothing_to_choose_get_a_valid_runtime_interview(self):
        self.set_briefs(full_brief([DIRECT]), full_brief([DIRECT], questions="none"))
        interview, answers = self.automatic()
        derived, errors = W._marked_route_proposals(self.route, self.jobs, interview)
        self.assertEqual(errors, [])
        self.assertEqual(FI.validate({**derived, "summary": "-"}), [])
        self.assertEqual(list(derived["route_proposals"]["by_option"]), ["진행"])
        self.assertEqual(derived["route_proposals"]["by_option"]["진행"]["legs"][0]["shape"], "direct")
        self.assertEqual((answers["actor_kind"], answers["basis"]), ("supervisor", FI.AUTOMATIC_BASIS))
        self.assertEqual(FI.validate_answers(derived, answers), [])
        self.assertFalse(FI.answer_releases_gate("automatic", "frame-review"))   # no new release source
        with self.assertRaisesRegex(ValueError, "registered worker cannot claim supervisor"):
            FI.answer_actor_kind(answers, registered_worker=True)

    def test_a_question_left_a_divergence_an_approval_or_a_worker_caller_keeps_the_person_asked(self):
        cases = {
            "question": (full_brief([DIRECT]), full_brief([DIRECT], questions="1. 이번에 같이 고칠까요?")),
            "no-section": (full_brief([DIRECT]), brief([DIRECT]).replace("## 7. Questions\n\nnone\n", "")),
            "diverged": (full_brief([DIRECT]), full_brief([CODE_STAGED])),
            "approval": (full_brief([LAB_SETUP]), full_brief([LAB_SETUP])),
            "thin-brief": (brief([DIRECT]), brief([DIRECT])),
        }
        for name, briefs in cases.items():
            with self.subTest(name):
                self.set_briefs(*briefs)
                self.assertIsNone(self.automatic())
        self.set_briefs(full_brief([DIRECT]), full_brief([DIRECT]))
        self.assertIsNotNone(self.automatic())
        for node in F.FRAME_IDS:
            with self.subTest("brief-missing", node=node):
                # The decision opens only with both briefs (U4); a missing one is never agreed for the person.
                self.set_briefs(full_brief([DIRECT]), full_brief([DIRECT]))
                (self.output / "shards" / node / "direction-brief.md").unlink()
                self.assertIsNone(self.automatic())
        self.set_briefs(full_brief([DIRECT]), full_brief([DIRECT]))
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_REGISTERED_WORKER": "1"}):
            self.assertIsNone(self.automatic())

    def test_an_agreed_direction_past_the_intents_not_doing_is_asked(self):
        summary = "frame-review에 새 게이트를 추가한다"
        self.set_briefs(full_brief([DIRECT], summary=summary), full_brief([DIRECT], summary=summary))
        self.assertIsNotNone(self.automatic())
        self.route = {**self.route, "work_request": {**self.route["work_request"],
                                                     "text": "안 할 것: 새 게이트·필수 입력\n\n" + self.route["work_request"]["text"]}}
        self.assertIsNone(self.automatic())          # both legs agree, but only the person may choose it

    def test_section_seven_reads_none_in_either_language_and_anything_else_as_a_question(self):
        for body, left in (("없음.", False), ("없다(0건).", False), ("0개 — 모두 코드로 정한다.", False),
                           ("None.", False), ("", False), ("1. 지울까요?", True), ("없음을 확인할 질문", True)):
            with self.subTest(body=body):
                self.assertEqual(FI.user_questions_left(f"## 7. Questions\n\n{body}\n\n## 8. Next\n\nx\n"), left)
        self.assertTrue(FI.user_questions_left("## 6. Risks\n\nx\n"))


class AutomaticDirectionOneLegTest(StartBase):
    """A one-leg frame has no second leg to disagree with: with nothing to choose it is not asked
    either. Every condition that keeps a person's say still asks (WORKFLOW §0.4)."""
    FRAME_INTENSITY = "quick"

    def automatic(self):
        root, record, output = W._framed_cycle(self.route)
        return W._automatic_direction(self.route, W._proposal_rows(self.route, self.jobs, root, record, output), output)

    def one_brief(self, text):
        (self.output / "shards" / "frame" / "direction-brief.md").write_text(text, encoding="utf-8")

    def test_one_valid_proposal_with_nothing_to_choose_is_recorded_not_asked(self):
        self.assertEqual(RP.frame_legs(self.route), ("frame",))
        self.one_brief(full_brief([DIRECT]))
        interview, answers = self.automatic()
        self.assertEqual(interview["frame_legs"], 1)
        derived, errors = W._marked_route_proposals(self.route, self.jobs, interview)
        self.assertEqual(errors, [])
        self.assertEqual(FI.validate({**derived, "summary": "-"}), [])
        self.assertEqual(FI.validate_answers(derived, answers), [])
        self.assertEqual((answers["actor_kind"], answers["basis"]), ("supervisor", FI.AUTOMATIC_BASIS))
        self.assertEqual(list(derived["route_proposals"]["by_option"]), ["진행"])
        self.assertEqual(answers["answers"][FI.ROUTE_QUESTION_ID]["note"], "자동: 한 갈래 검토가 물을 것을 남기지 않음")
        with self.assertRaisesRegex(ValueError, "registered worker cannot claim supervisor"):
            FI.answer_actor_kind(answers, registered_worker=True)

    def test_a_question_only_the_person_can_answer_keeps_the_person_asked(self):
        for name, text in {"question": full_brief([DIRECT], questions="1. 이번에 같이 고칠까요?"),
                           "no-section": brief([DIRECT]).replace("## 7. Questions\n\nnone\n", ""),
                           "thin-brief": brief([DIRECT])}.items():
            with self.subTest(name):
                self.one_brief(text)
                self.assertIsNone(self.automatic())

    def test_a_part_with_a_start_approval_keeps_the_person_asked(self):
        self.one_brief(full_brief([LAB_SETUP]))
        root, record, output = W._framed_cycle(self.route)
        rows = W._proposal_rows(self.route, self.jobs, root, record, output)
        self.assertTrue(W._start_approval_keys(rows[0]))      # the fixture really carries one
        self.assertIsNone(self.automatic())

    def test_a_repository_that_must_be_prepared_keeps_the_person_asked(self):
        self.one_brief(full_brief([DIRECT]))
        self.assertIsNotNone(self.automatic())
        root, record, output = W._framed_cycle(self.route)
        rows = W._proposal_rows(self.route, self.jobs, root, record, output)
        rows[0]["repository_preparation"] = [{"state": "create-after-approval", "path": "/x/y"}]
        with mock.patch.object(W, "_proposal_rows", return_value=rows):
            self.assertIsNone(self.automatic())

    def test_a_proposal_the_compile_cut_or_left_out_something_of_keeps_the_person_asked(self):
        self.one_brief(full_brief([DIRECT]))
        self.assertIsNotNone(self.automatic())
        root, record, output = W._framed_cycle(self.route)
        rows = W._proposal_rows(self.route, self.jobs, root, record, output)
        rows[0]["read_notes"] = ["entry-approval-mismatch"]
        with mock.patch.object(W, "_proposal_rows", return_value=rows):
            self.assertIsNone(self.automatic())

    def test_a_direction_past_the_intents_not_doing_keeps_the_person_asked(self):
        summary = "frame-review에 새 게이트를 추가한다"
        self.one_brief(full_brief([DIRECT], summary=summary))
        self.assertIsNotNone(self.automatic())
        self.route = {**self.route, "work_request": {**self.route["work_request"],
                                                     "text": "안 할 것: 새 게이트·필수 입력\n\n" + self.route["work_request"]["text"]}}
        self.assertIsNone(self.automatic())

    def test_a_leg_without_a_valid_proposal_or_a_worker_caller_keeps_the_person_asked(self):
        self.one_brief("not a brief at all")
        self.assertIsNone(self.automatic())
        self.one_brief(full_brief([DIRECT]))
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_REGISTERED_WORKER": "1"}):
            self.assertIsNone(self.automatic())

    def test_the_one_leg_notice_says_one_review_and_the_two_leg_notice_is_unchanged(self):
        self.one_brief(full_brief([DIRECT]))
        interview, answers = self.automatic()
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp, "XDG_CONFIG_HOME": tmp + "/xdg", "CLAUDE_CONFIG_DIR": tmp + "/claude"}
            with mock.patch.dict(os.environ, env):
                os.environ.pop("FLEET_NOW_LANG", None)
                english = W._automatic_direction_notice_text(interview, answers)
                os.environ["FLEET_NOW_LANG"] = "ko"
                korean = W._automatic_direction_notice_text(interview, answers)
                two_leg = W._automatic_direction_notice_text({k: v for k, v in interview.items() if k != "frame_legs"},
                                                             answers)
        self.assertEqual(english, "[Direction notice] The review left nothing to ask, so work started without "
                                  "asking: Do the work. If anything needs fixing, let me know in your next message.")
        self.assertEqual(korean, "[방향 통지] 검토가 물을 것을 남기지 않아 묻지 않고 시작했습니다: Do the work. "
                                 "고칠 점이 있으면 다음 말로 알려 주세요.")
        self.assertEqual(two_leg, "[방향 통지] 두 갈래 검토가 같은 방향을 내고 물을 것을 남기지 않아 묻지 않고 시작했습니다"
                                  ": Do the work. 고칠 점이 있으면 다음 말로 알려 주세요.")


class AutomaticDirectionStartTest(F.FramedStartTest):
    """The start that reaches the interview releases it itself, once, through the real settle path."""

    def test_nothing_to_choose_releases_through_the_runtime_and_settles_for_real(self):
        self.start()
        self.ready = True
        record = P.list_cycle_records(self.root)[0]
        cycle = P.cycle_dir(self.root, record["campaign_id"], record["cycle_id"], record) / "artifacts"
        for node in F.FRAME_IDS:
            (cycle / "shards" / node).mkdir(parents=True, exist_ok=True)
            (cycle / "shards" / node / "direction-brief.md").write_text(full_brief([DIRECT]), encoding="utf-8")
        seen = []

        def step(route, path, jobs, **kw):
            seen.append(kw)
            if kw.get("automatic"):
                self.released = True
                return {"state": "released", "decision": "proceed"}
            return {"state": "needs-interview", "required_action": "prepare-frame-question", "next_step": "go"}
        W.frame_interview_step.side_effect = step
        W._ROUTE_MODULE = R
        self.addCleanup(setattr, W, "_ROUTE_MODULE", None)
        settled = []
        real_settle = W._framed_settle

        def settle(*args, **kw):
            settled.append(args[0]["route_id"])
            return real_settle(*args, **kw)
        with mock.patch.object(W, "_framed_settle", side_effect=settle):
            result = self.start()
        self.assertEqual([bool(kw.get("automatic")) for kw in seen], [False, True])
        automatic = seen[1]
        self.assertEqual(json.loads(Path(automatic["answers"]).read_text())["basis"], FI.AUTOMATIC_BASIS)
        self.assertTrue(str(automatic["interview"]).startswith(str(cycle / W.AUTOMATIC_DIRECTION_DIR)))
        self.assertEqual(settled, [self.route["route_id"]])          # the real settle ran
        self.assertIn("state", result)
        self.assertEqual(len(self.calls), len(RP.frame_legs(self.route)))   # one launch per frame leg, no question asked


class AutomaticDirectionOneLegStartTest(AutomaticDirectionStartTest):
    """The same real start for a one-leg frame: released by the runtime, settled for real, nothing asked."""
    FRAME_INTENSITY = "quick"

    def test_nothing_to_choose_releases_through_the_runtime_and_settles_for_real(self):
        self.assertEqual(RP.frame_legs(self.route), ("frame",))
        super().test_nothing_to_choose_releases_through_the_runtime_and_settles_for_real()


class AutomaticDirectionNoticeTest(StartBase):
    """The first leg's receipt -- the one the parent actually gets -- carries the notice, every time."""

    def recorded(self, *, actor_kind="supervisor", basis=FI.AUTOMATIC_BASIS):
        self.set_briefs(full_brief([DIRECT]), full_brief([DIRECT]))
        root, record, output = W._framed_cycle(self.route)
        interview, answers = W._automatic_direction(
            self.route, W._proposal_rows(self.route, self.jobs, root, record, output), output)
        self.interview, _ = W._marked_route_proposals(self.route, self.jobs, interview)
        self.answers = {**answers, "actor_kind": actor_kind}
        if basis is None:
            self.answers.pop("basis")

    def test_the_started_leg_receipt_and_its_replay_carry_the_direction_notice(self):
        self.recorded()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            first = self.settle()
        self.assertTrue(first["direction_notice"].startswith("[방향 통지]"))   # this suite declares Korean
        self.assertIn("Do the work", first["direction_notice"])
        self.assertTrue(first["next_step"].startswith(W.DIRECTION_NOTICE_STEP))
        self.assertIn(first["direction_notice"], stderr.getvalue())
        self.assertEqual(len(self.leg_routes()), 1)                     # the leg really started
        replay = self.settle()
        self.assertEqual(replay["direction_notice"], first["direction_notice"])

    def declare(self, language):
        """The operator's language on an isolated preference path; None is no declaration (English)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"HOME": tmp.name, "XDG_CONFIG_HOME": tmp.name + "/xdg", "CLAUDE_CONFIG_DIR": tmp.name + "/claude"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("FLEET_NOW_LANG", None)
        if language:
            os.environ["FLEET_NOW_LANG"] = language

    def test_the_notice_is_english_by_default_and_korean_when_declared(self):
        self.recorded()
        self.declare(None)
        english = W._automatic_direction_notice_text(self.interview, self.answers)
        self.assertEqual(english, "[Direction notice] The two review legs agreed on a direction and left nothing "
                                  "to ask, so work started without asking: Do the work. If anything needs fixing, "
                                  "let me know in your next message.")
        self.assertIsNone(re.search(r"[\uac00-\ud7a3]", english))
        self.declare("ko")
        self.assertEqual(W._automatic_direction_notice_text(self.interview, self.answers),
                         "[방향 통지] 두 갈래 검토가 같은 방향을 내고 물을 것을 남기지 않아 묻지 않고 시작했습니다"
                         ": Do the work. 고칠 점이 있으면 다음 말로 알려 주세요.")

    def test_a_proposal_without_a_summary_uses_the_catalog_wording_for_the_direction(self):
        for language, means in ((None, "Start in the direction both legs agreed on"),
                                ("ko", "두 갈래가 함께 낸 방향대로 시작합니다")):
            with self.subTest(language=language):
                self.declare(language)
                self.set_briefs(full_brief([DIRECT]), full_brief([DIRECT]))
                root, record, output = W._framed_cycle(self.route)
                rows = W._proposal_rows(self.route, self.jobs, root, record, output)
                for row in rows:
                    row["proposal"] = {**row["proposal"], "summary": ""}
                interview, answers = W._automatic_direction(self.route, rows, output)
                self.assertEqual(interview["questions"][0]["options"][0]["means"], means)
                self.assertIn(means, W._automatic_direction_notice_text(interview, answers))

    def test_a_persons_answer_starts_the_leg_without_a_notice(self):
        self.recorded(actor_kind="user", basis=None)
        result = self.settle()
        self.assertNotIn("direction_notice", result)
        self.assertNotIn(W.DIRECTION_NOTICE_STEP, str(result.get("next_step") or ""))


for _name in dir(F.FramedStartTest):
    if _name.startswith("test_") and _name not in AutomaticDirectionStartTest.__dict__:
        setattr(AutomaticDirectionStartTest, _name, None)


class NonFramedClosedRouteTest(T.ProducerTestBase):
    """A closed direct route keeps its values; only the observation receipt reference is additive."""

    def test_a_closed_direct_route_replays_completed_with_its_old_fields_and_no_framed_or_plan_fields(self):
        with mock.patch.dict(os.environ, F.clean_environment(), clear=True):
            os.environ.update(AGENT_HOME=str(R.ROOT), AGENT_DISPATCH_JOBS=str(self.jobs))
            self.activate()
            route = R.compose_route(
                capability="autopilot-code", capability_mode=None, shape="direct", graph=None, slug="plain-direct",
                cwd=R.ROOT, artifact_root=self.root, spec_read="fixture", campaign_key="plain-key",
                work_request={"text": "Do the small thing", "owner_harness": None})
            route_file = Path(L.admit_runtime_route(self.root, route).route_file)
            self.close(route, route_file)
            first = W.start_work(route, route_file, self.jobs)
            again = W.start_work(route, route_file, self.jobs)
        self.assertEqual(first, again)
        self.assertEqual(set(first) - {"receipt_file"}, {"route_file", "route_id", "launches", "owner_started", "advisories",
                                      "resume_command", "state", "required_action", "outcome"})
        self.assertEqual(Path(first["receipt_file"]).parent, self.jobs.parent / "start-receipts")
        self.assertEqual((first["state"], first["required_action"]), ("completed", "advance-completed"))
        self.assertIs(first["outcome"]["terminal_gate_proven"], True)
        for new in ("next_leg", "route_decision", "record_file", "selected"):
            self.assertNotIn(new, first)


if __name__ == "__main__":
    unittest.main()
