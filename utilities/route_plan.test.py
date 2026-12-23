#!/usr/bin/env python3
"""Section 8 extraction and validation, `--route-plan` compile and verify, and `next_leg`.

The parser tests are pure. Validation and compile tests use the real compose/compile code with
fixed readiness evidence, and assert that validating writes nothing, starts nothing and records
nothing.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# The card screens these tests compare are Korean and UI text defaults to English,
# so this suite declares the Korean operator language itself (tools/i18n/ui_text.py).
os.environ["FLEET_NOW_LANG"] = "Korean"

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools"))
from split_module_fixture import patch_split  # noqa: E402


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


S = _load("framed_start_for_route_plan", "framed_start.test.py")
F, T, R, P = S.F, S.T, S.R, S.P
import route_plan as RP  # noqa: E402

DIRECT, CODE_STAGED, LAB_SETUP, brief = S.DIRECT, S.CODE_STAGED, S.LAB_SETUP, S.brief


def fenced(text):
    return "## 8. 경로 조립 제안\n\n```yaml\n" + text + "```\n"


class ExtractionTest(unittest.TestCase):
    def test_optional_deliverable_purpose_and_approved_paths(self):
        leg = {**DIRECT, "delivers": "deliverable", "applies": ["assets/logo.svg", "assets/logo.svg", "doc/a.md"]}
        proposal, _, notes = RP.parse_proposal_with_notes(brief([leg]))
        self.assertEqual(proposal["legs"][0]["delivers"], "deliverable")
        self.assertEqual(proposal["legs"][0]["applies"], ["assets/logo.svg", "doc/a.md"])
        self.assertEqual(notes, [])
        for paths in (["/absolute"], ["a/../b"], ["a//b"], ["./a"], ["a/"], ["a\x00b"], ["p"] * 21, "a"):
            with self.subTest(paths=paths):
                notes = []
                fields = RP._plan_fields({"delivers": "maybe", "applies": paths}, 0, notes)
                self.assertEqual(fields, {})
                self.assertEqual(notes, ["ignored:legs[0].delivers", "ignored:legs[0].applies"])

    def test_frame_leg_decision_defaults_guards_and_normalizes_reasons(self):
        decide = RP.frame_leg_decision
        self.assertEqual(decide(None), (2, "default", "기본"))
        self.assertEqual(decide("strong"), (2, "explicit", "--intensity strong 표시"))
        self.assertEqual(decide("quick", "utilities/x.py 확인"),
                         (1, "explicit", "간단 표시 --intensity quick"))
        self.assertEqual(decide("quick", "utilities/x.py 확인\ncore/WORKFLOW.md"),
                         (2, "automatic", "자동 지킴: --intensity quick이지만 과제에 core/WORKFLOW.md"))
        self.assertEqual(decide("quick", "adapters/claude/a.py adapters/codex/b.py"),
                         (2, "automatic", "자동 지킴: --intensity quick이지만 과제에 어댑터 둘 이상"))
        self.assertEqual(decide("quick", "clean", {"capability": "autopilot-spec"}),
                         (2, "automatic", "자동 지킴: --intensity quick이지만 과제에 autopilot-spec 작업"))
        self.assertEqual(decide("direct", "adapters/claude/a.py adapters/codex/b.py")[0], 2)
        self.assertEqual(decide("quick", "clean", {"capability": "autopilot-spec"})[0], 2)
        self.assertEqual(decide("quick", "score/a.py hardcore/b.py adapters/codex-extra/a.py notprd.md")[0], 1)
        self.assertEqual(decide("quick", "/tmp/work/prd.md")[0], 2)

    def test_frame_signals_are_the_signs_the_frame_width_reads_and_never_decide_anything(self):
        signals = RP.frame_signals
        self.assertEqual(signals("utilities/x.py 확인"), [])
        self.assertEqual(signals("core/WORKFLOW.md 고침"), [("protected-path", "core/WORKFLOW.md")])
        self.assertEqual(signals("adapters/claude/a.py adapters/codex/b.py"), [("adapters", "claude,codex")])
        self.assertEqual(signals("adapters/claude/a.py"), [])
        self.assertEqual(signals("clean", "autopilot-spec"), [("capability", "autopilot-spec")])
        self.assertEqual(signals("clean", "autopilot-ship"), [("capability", "autopilot-ship")])
        self.assertEqual(signals("clean", "autopilot-code"), [])
        self.assertEqual([kind for kind, _ in signals("spec/a.md adapters/claude/a adapters/codex/b", "autopilot-spec")],
                         ["protected-path", "adapters", "capability"])
        self.assertEqual(signals(None), [])

    def parse(self, text):
        return RP.parse_proposal(text)

    def reason(self, text):
        with self.assertRaises(RP.ProposalError) as caught:
            RP.parse_proposal(text)
        return str(caught.exception)

    def test_a_valid_block_is_read_and_normalized(self):
        proposal = self.parse(brief([DIRECT, CODE_STAGED], summary="Two steps", approvals=[
            {"key": "full-run", "leg": 1, "question": "run-ok"}]))
        self.assertEqual(proposal["summary"], "Two steps")
        self.assertEqual([leg["shape"] for leg in proposal["legs"]], ["direct", "staged"])
        self.assertEqual(proposal["legs"][0], {"capability": "autopilot-code", "mode": None, "shape": "direct",
                                                "graph": None, "intensity": None, "why": "one small edit"})
        self.assertEqual(proposal["legs"][1]["graph"], ["plan", "execute", "test", "report"])
        self.assertEqual(proposal["entry_approvals"], [{"key": "full-run", "leg": 1, "question": "run-ok"}])

    def test_plan_fields_are_sealed_with_stable_ids_and_a_malformed_one_is_left_out(self):
        leg = {**DIRECT, "done_when": ["tests pass", {"text": "report written", "check": "test -f report.md"}],
               "verify": "run the abort tests", "hands_over": ["reports/latency.md"],
               "parallel": ["slice a", "slice b"], "extra_stages": [{"id": "measure", "unit": "qa/test", "after": "test"}]}
        proposal, _, notes = RP.parse_proposal_with_notes(brief([leg]))
        sealed = proposal["legs"][0]
        self.assertEqual(sealed["done_when"], [{"id": "d1", "text": "tests pass"},
                                               {"id": "d2", "text": "report written", "check": "test -f report.md"}])
        self.assertEqual((sealed["verify"], sealed["hands_over"], sealed["parallel"]),
                         ("run the abort tests", ["reports/latency.md"], ["slice a", "slice b"]))
        self.assertEqual(sealed["extra_stages"], [{"id": "measure", "unit": "qa/test", "after": "test"}])
        self.assertEqual(notes, [])
        bad = {**DIRECT, "done_when": [], "verify": "", "hands_over": [{"x": 1}], "extra_stages": [{"unit": "qa/test"}]}
        proposal, _, notes = RP.parse_proposal_with_notes(brief([bad]))
        self.assertEqual(set(proposal["legs"][0]), {"capability", "mode", "shape", "graph", "intensity", "why"})
        self.assertEqual(sorted(notes), ["ignored:legs[0].done_when", "ignored:legs[0].extra_stages",
                                         "ignored:legs[0].hands_over", "ignored:legs[0].verify"])
        self.assertEqual(RP.parse_proposal_with_notes(brief([{**DIRECT, "done_when": "one line"}]))[0]
                         ["legs"][0]["done_when"], [{"id": "d1", "text": "one line"}])

    def test_parallel_keeps_all_valid_items_and_notes_only_malformed_indexes(self):
        for count in (8, 9, 16, 32):
            with self.subTest(count=count):
                values = [f"slice {index:02d}" for index in range(count)]
                proposal, _, notes = RP.parse_proposal_with_notes(brief([{**DIRECT, "parallel": values}]))
                self.assertEqual(proposal["legs"][0]["parallel"], values)
                self.assertEqual(notes, [])

        values = [" first ", {}, "  ", "last", "x" * 201]
        proposal, _, notes = RP.parse_proposal_with_notes(brief([{**DIRECT, "parallel": values}]))
        self.assertEqual(proposal["legs"][0]["parallel"], ["first", "last"])
        self.assertEqual(notes, ["ignored:legs[0].parallel[1]", "ignored:legs[0].parallel[2]",
                                 "ignored:legs[0].parallel[4]"])

        proposal, _, notes = RP.parse_proposal_with_notes(brief([{**DIRECT, "parallel": "one slice"}]))
        self.assertEqual(proposal["legs"][0]["parallel"], ["one slice"])
        self.assertEqual(notes, [])
        proposal, _, notes = RP.parse_proposal_with_notes(brief([{**DIRECT, "parallel": ["x" * 200]}]))
        self.assertEqual(proposal["legs"][0]["parallel"], ["x" * 200])
        self.assertEqual(notes, [])

        proposal, _, notes = RP.parse_proposal_with_notes(brief([{**DIRECT, "parallel": [{}, " "]}]))
        self.assertNotIn("parallel", proposal["legs"][0])
        self.assertEqual(notes, ["ignored:legs[0].parallel[0]", "ignored:legs[0].parallel[1]"])
        proposal, _, notes = RP.parse_proposal_with_notes(brief([{**DIRECT, "parallel": []}]))
        self.assertNotIn("parallel", proposal["legs"][0])
        self.assertEqual(notes, ["ignored:legs[0].parallel"])

        proposal, _, notes = RP.parse_proposal_with_notes(brief([{**DIRECT, "hands_over": [f"h{i}" for i in range(9)],
                                                                   "parallel": [f"p{i}" for i in range(16)]}]))
        self.assertNotIn("hands_over", proposal["legs"][0])
        self.assertEqual(proposal["legs"][0]["parallel"], [f"p{i}" for i in range(16)])
        self.assertEqual(notes, ["ignored:legs[0].hands_over"])

    def test_later_results_are_read_only_when_valid_and_never_change_a_proposal_without_them(self):
        plain, _, plain_notes = RP.parse_proposal_with_notes(brief([DIRECT]))
        self.assertNotIn("later", plain)
        self.assertEqual(plain_notes, [])
        for written, kept in ((["a result", " padded "], ["a result", "padded"]), ("one result", ["one result"])):
            with self.subTest(written=written):
                proposal, _, notes = RP.parse_proposal_with_notes(brief([DIRECT], later=written))
                self.assertEqual((proposal["later"], notes), (kept, []))
        for bad in ([""], ["   "], ["x" * 201], [f"r{i}" for i in range(9)], [1], ["ok", None]):
            with self.subTest(bad=bad):
                proposal, _, notes = RP.parse_proposal_with_notes(brief([DIRECT], later=bad or None))
                if bad:
                    self.assertNotIn("later", proposal)
                    self.assertEqual(notes, ["ignored:later"])
        edge, _, _ = RP.parse_proposal_with_notes(brief([DIRECT], later=["x" * 200] * 8))
        self.assertEqual(len(edge["later"]), 8)
        rows = lambda later: [{"proposal": RP.parse_proposal_with_notes(brief([DIRECT], later=later))[0],
                               "facts": {"legs": [], "start_approvals": []}} for _ in range(1)]
        same = rows(["a"]) + rows(["a"])
        other = rows(["a"]) + rows(["b"])
        none = rows(["a"]) + rows(None)
        self.assertTrue(RP.same_start_meaning(same))
        self.assertFalse(RP.same_start_meaning(other))
        self.assertFalse(RP.same_start_meaning(none))
        self.assertTrue(RP.same_start_meaning(rows(None) + rows(None)))

    def approvals_of(self, *questions, key="full-run"):
        rows = "".join(f"    - {{key: {key}, leg: 0, question: {q}}}\n" for q in questions)
        text = ("route_proposal_v1:\n  summary: s\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"
                "  entry_approvals:\n" + rows)
        return fenced(text)

    def test_a_question_id_that_is_not_a_slug_is_normalized_not_refused(self):
        cases = {
            "문서시작": "full-run-leg0",                       # nothing ASCII left: <key>-leg<leg>
            "Docs Start": "docs-start",                      # lower-cased, runs of other characters -> -
            "  Docs__Start!! ": "docs-start",
            "2nd-run": "q-2nd-run",                          # a leading digit gets a q- prefix
            "run-ok": "run-ok",                              # a slug is kept
            "a" * 40: "a" * 32,                              # 32 characters at most
            "a" * 31 + "-" + "b" * 5: "a" * 31,              # the cut never leaves a trailing -
        }
        for original, expected in cases.items():
            with self.subTest(original):
                proposal = self.parse(self.approvals_of(f"'{original}'"))
                self.assertEqual(proposal["entry_approvals"], [{"key": "full-run", "leg": 0, "question": expected}])
                self.assertTrue(RP._SLUG.fullmatch(expected), expected)

    def test_normalized_ids_that_collide_get_a_numeric_suffix_inside_32_characters(self):
        long_a, long_b = "x" * 40, "x" * 36 + "-zzzz"      # both cut to the same 32 characters
        proposal = self.parse(self.approvals_of(f"'{long_a}'", f"'{long_b}'", "'xx'", "'xx'"))
        ids = [row["question"] for row in proposal["entry_approvals"]]
        self.assertEqual(ids, ["x" * 32, "x" * 30 + "-2", "xx", "xx"])   # a slug the brief repeats is left as written
        self.assertTrue(all(RP._SLUG.fullmatch(i) for i in ids), ids)
        korean = self.parse(self.approvals_of("'문서'", "'시작'", "'full-run-leg0'"))
        self.assertEqual([r["question"] for r in korean["entry_approvals"]],
                         ["full-run-leg0-2", "full-run-leg0-3", "full-run-leg0"])

    def test_the_original_question_id_stays_in_the_source_and_is_listed_for_display(self):
        text = self.approvals_of("'문서시작'", "run-ok", "'Docs Start'")
        proposal, source = RP.parse_proposal_with_source(text)
        self.assertIn("문서시작", source)
        self.assertEqual(proposal["entry_approvals"][0], {"key": "full-run", "leg": 0, "question": "full-run-leg0"})
        self.assertEqual(RP.question_renames(source), [
            {"key": "full-run", "leg": 0, "question": "full-run-leg0", "original": "문서시작"},
            {"key": "full-run", "leg": 0, "question": "docs-start", "original": "Docs Start"}])
        self.assertEqual(RP.question_renames(self.approvals_of("run-ok").split("```")[1].replace("yaml\n", "", 1)), [])
        self.assertEqual(RP.question_renames("not: [yaml"), [])

    def test_a_non_string_question_or_a_bad_row_is_still_refused(self):
        for bad in ("123", "[a]", "{a: b}", "null", "true"):
            with self.subTest(bad):
                self.assertEqual(self.reason(self.approvals_of(bad)), "schema-invalid:entry_approvals")
        for row in ("{key: full-run, leg: 5, question: a}", "{key: full-run, leg: true, question: a}",
                    "{key: full-run, leg: 0}", "{key: full-run, leg: 0, question: a, extra: 1}"):
            with self.subTest(row):
                text = ("route_proposal_v1:\n  summary: s\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"
                        f"  entry_approvals:\n    - {row}\n")
                self.assertEqual(self.reason(fenced(text)), "schema-invalid:entry_approvals")

    def test_every_none_reason(self):
        ok = "route_proposal_v1:\n  summary: s\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"
        cases = {
            "section-missing": "## 1. Problem\n\nx\n" + "",
            "block-missing": "## 8. 경로 조립 제안\n\nno block here\n",
            "yaml-invalid": fenced("route_proposal_v1: [unclosed\n"),
            "yaml-alias": fenced("route_proposal_v1:\n  summary: &a s\n  legs:\n    - {capability: autopilot-code, shape: direct}\n  x: *a\n"),
            "yaml-tag": fenced("route_proposal_v1:\n  summary: !custom s\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"),
            "yaml-invalid-duplicate": fenced("route_proposal_v1:\n  summary: a\n  summary: b\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"),
            "schema-invalid:document": fenced("route_proposal_v1: [not, a, mapping]\n"),
            "schema-invalid:legs": fenced("route_proposal_v1:\n  summary: s\n  legs: []\n"),
            "schema-invalid:summary": fenced("route_proposal_v1:\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"),
            "schema-invalid:legs[0].shape": fenced("route_proposal_v1:\n  summary: s\n  legs:\n    - {capability: autopilot-code, shape: batch}\n"),
            "schema-invalid:legs[0].graph-only-staged": fenced(
                "route_proposal_v1:\n  summary: s\n  legs:\n    - {capability: autopilot-code, shape: direct, graph: [execute]}\n"),
            "leg-invalid:0:frame-stage-not-allowed": fenced(
                "route_proposal_v1:\n  summary: s\n  legs:\n    - {capability: autopilot-code, shape: staged, graph: [frame, plan]}\n"),
            "schema-invalid:entry_approvals": fenced(
                ok + "  entry_approvals:\n    - {key: bogus, leg: 0, question: q}\n"),
            "section-too-large": fenced(ok + "  # " + "x" * RP.MAX_SECTION_BYTES + "\n"),
        }
        for expected, text in cases.items():
            with self.subTest(expected):
                reason = self.reason(text)
                self.assertTrue(reason.startswith(expected.split("-duplicate")[0]), (expected, reason))
        self.assertEqual(self.reason("x" * (RP.MAX_BRIEF_BYTES + 1)), "brief-too-large")

    def test_five_legs_and_five_approvals_are_refused(self):
        legs = "".join("    - {capability: autopilot-code, shape: direct}\n" for _ in range(5))
        self.assertEqual(self.reason(fenced("route_proposal_v1:\n  summary: s\n  legs:\n" + legs)), "schema-invalid:legs")

    def test_only_a_yaml_fence_with_the_schema_counts_and_only_section_8(self):
        body = "route_proposal_v1:\n  summary: s\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"
        self.assertEqual(self.reason("## 8. 경로 조립 제안\n\n```json\n" + body + "```\n"), "block-missing")
        self.assertEqual(self.reason("## 8. 경로 조립 제안\n\n```yaml\nsomething: else\n```\n"), "block-missing")
        elsewhere = "## 7. Questions\n\n```yaml\n" + body + "```\n\n## 8. 경로 조립 제안\n\nnone\n"
        self.assertEqual(self.reason(elsewhere), "block-missing")
        after = "## 8. 경로 조립 제안\n\nnone\n\n## 9. Notes\n\n```yaml\n" + body + "```\n"
        self.assertEqual(self.reason(after), "block-missing")
        heading_variants = ("### 8. 경로 조립 제안", "8. **경로 조립 제안**", "## 8) 경로 조립 제안 (proposal)",
                            "## 8. Route proposal", "**8. Route proposal**", "8) Route", "## 8 Route")
        for heading in heading_variants:
            with self.subTest(heading):
                self.assertEqual(self.parse(f"{heading}\n\n```yaml\n{body}```\n")["legs"][0]["shape"], "direct")
        self.assertEqual(self.reason("## 80. Route proposal\n\nnone\n"), "section-missing")

    def test_a_numbered_list_running_past_8_does_not_hide_section_8(self):
        body = "route_proposal_v1:\n  summary: s\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"
        risks = "## 6. Open Risks\n\n" + "".join(f"{n}. risk {n}\n" for n in range(1, 10))
        listed = "## 8. Route proposal\n\n1. first read this\n9. then this\n\n```yaml\n" + body + "```\n"
        for text in (risks + "\n## 7. Questions\n\nnone\n\n## 8. Route proposal\n\n```yaml\n" + body + "```\n",
                     risks + "\n8) Route\n\n```yaml\n" + body + "```\n",
                     listed):
            with self.subTest(text[:40]):
                self.assertEqual(self.parse(text)["legs"][0]["shape"], "direct")
        self.assertEqual(self.reason(risks + "\n## 8. Route proposal\n\nnone\n"), "block-missing")

    def test_numbered_risks_do_not_adopt_a_proposal_from_section_7(self):
        body = "route_proposal_v1:\n  summary: actual section 8\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"
        risks = "## 6. Open Risks\n\n" + "".join(f"{n}. risk {n}\n" for n in range(1, 10))
        elsewhere = (risks + "\n## 7. Questions\n\n```yaml\n"
                     + body.replace("actual section 8", "wrong section 7") + "```\n\n")
        for heading in ("## 8. Route proposal", "## 8. 경로 조립 제안",
                        "**8. Route proposal**", "8) Route"):
            with self.subTest(heading):
                self.assertEqual(self.reason(elsewhere + heading + "\n\nnone\n"), "block-missing")
                actual = elsewhere + heading + "\n\n```yaml\n" + body + "```\n"
                self.assertEqual(self.parse(actual)["summary"], "actual section 8")

    def test_a_brief_with_no_section_8_heading_is_read_whole_and_says_so(self):
        body = "route_proposal_v1:\n  summary: s\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"
        proposal, _, notes = RP.parse_proposal_with_notes("## Route\n\n```yaml\n" + body + "```\n")
        self.assertEqual(proposal["legs"][0]["shape"], "direct")
        self.assertEqual(notes, ["section-8-heading-missing:read-whole-brief"])

    def test_several_blocks_read_the_first_one_that_holds_a_proposal(self):
        ok = "route_proposal_v1:\n  summary: first\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"
        other = ok.replace("first", "second")
        proposal, _, notes = RP.parse_proposal_with_notes(fenced(ok) + "\n```yaml\n" + other + "```\n")
        self.assertEqual((proposal["summary"], notes), ("first", ["blocks:2:read-1"]))
        broken = fenced("route_proposal_v1: [unclosed\n") + "\n```yaml\n" + other + "```\n"
        proposal, _, notes = RP.parse_proposal_with_notes(broken)
        self.assertEqual((proposal["summary"], notes), ("second", ["blocks:2:read-2"]))

    def test_unknown_fields_are_ignored_and_named(self):
        text = fenced("route_proposal_v1:\n  summary: s\n  done_when: [tests pass]\n  legs:\n"
                      "    - {capability: autopilot-code, shape: direct, budget: 2h}\nnote: x\n")
        proposal, _, notes = RP.parse_proposal_with_notes(text)
        self.assertEqual(proposal["legs"][0]["capability"], "autopilot-code")
        self.assertNotIn("budget", proposal["legs"][0])
        self.assertEqual(notes, ["ignored:note", "ignored:done_when", "ignored:legs[0]:budget"])

    def test_a_proposal_may_write_team_and_it_is_the_same_proposal_as_staged(self):
        # `team` is the person's word for the recorded shape `staged`; the leg keeps `staged`, and `staged` is still read.
        staged, _, staged_notes = RP.parse_proposal_with_notes(brief([CODE_STAGED]))
        team, _, team_notes = RP.parse_proposal_with_notes(brief([{**CODE_STAGED, "shape": "team"}]))
        self.assertEqual(team["legs"][0]["shape"], "staged")
        self.assertEqual(team, staged)
        self.assertEqual(team_notes, staged_notes)
        self.assertTrue(RP.same_proposal(team, staged))
        kept, _, notes = RP.parse_proposal_with_notes(brief([{**CODE_STAGED, "shape": "team", "size": "one-pass"}]))
        self.assertEqual((kept["legs"][0]["shape"], notes), ("staged", ["kept:legs[0].shape:staged-for-size-one-pass"]))
        self.assertEqual(self.reason(brief([{"capability": "autopilot-code", "shape": "teams"}])),
                         "schema-invalid:legs[0].shape")

    def test_size_chooses_an_omitted_shape_and_a_different_shape_is_kept_and_shown(self):
        for size, shape in RP.SIZE_SHAPE.items():
            with self.subTest(size=size):
                proposal, _, notes = RP.parse_proposal_with_notes(
                    brief([{"capability": "autopilot-code", "size": size, "why": "fits the work"}]))
                self.assertEqual((proposal["legs"][0]["shape"], proposal["legs"][0]["size"]), (shape, size))
                self.assertEqual(notes, [])
        kept, _, notes = RP.parse_proposal_with_notes(brief([{**CODE_STAGED, "size": "one-pass"}]))
        self.assertEqual((kept["legs"][0]["shape"], kept["legs"][0]["size"]), ("staged", "one-pass"))
        self.assertEqual(notes, ["kept:legs[0].shape:staged-for-size-one-pass"])
        odd, _, notes = RP.parse_proposal_with_notes(brief([{**DIRECT, "size": "huge"}]))
        self.assertNotIn("size", odd["legs"][0])
        self.assertEqual(notes, ["ignored:legs[0].size"])
        self.assertEqual(self.reason(brief([{"capability": "autopilot-code", "size": "huge"}])),
                         "schema-invalid:legs[0].shape")
        self.assertEqual(self.reason(brief([{"capability": "autopilot-code", "size": "one-pass",
                                             "graph": ["plan", "execute"]}])),
                         "schema-invalid:legs[0].graph-only-staged")
        # The size is shown to the person, not compared: an interview copy without it is the same route.
        bare = {"legs": [{key: value for key, value in kept["legs"][0].items() if key != "size"}]}
        self.assertTrue(RP.same_proposal(kept, bare))
        self.assertNotIn("size", self.parse(brief([DIRECT]))["legs"][0])
        # RV-1072: an interview copy written straight from the brief names the size
        # without the shape it decides; it is still the same route.
        sized, _, _ = RP.parse_proposal_with_notes(brief([{"capability": "autopilot-code",
                                                           "size": "one-pass"}]))
        raw_copy = {"legs": [{"capability": "autopilot-code", "size": "one-pass"}]}
        self.assertTrue(RP.same_proposal(sized, raw_copy))
        self.assertFalse(RP.same_proposal(sized, {"legs": [{"capability": "autopilot-draft",
                                                             "size": "one-pass"}]}))

    def test_cwd_is_optional_and_an_interview_cannot_silently_change_the_worktree(self):
        one = self.parse(brief([{**DIRECT, "cwd": "/existing/worktree one"}]))
        two = self.parse(brief([{**DIRECT, "cwd": "/existing/worktree two"}]))
        self.assertEqual(one["legs"][0]["cwd"], "/existing/worktree one")
        self.assertTrue(RP.same_proposal(one, one))
        self.assertFalse(RP.same_proposal(one, two))
        self.assertNotIn("cwd", self.parse(brief([DIRECT]))["legs"][0])

    def test_an_indented_fence_under_a_list_item_is_read(self):
        body = "route_proposal_v1:\n  summary: s\n  legs:\n    - {capability: autopilot-code, shape: direct}\n"
        indented = "".join("   " + line + "\n" for line in body.splitlines())
        text = "8. **경로 조립 제안**\n\n   ```yaml\n" + indented + "   ```\n"
        self.assertEqual(self.parse(text)["legs"][0]["capability"], "autopilot-code")

    def test_a_runtime_without_yaml_reports_it(self):
        text = brief([DIRECT])
        with mock.patch.dict(sys.modules, {"yaml": None}):
            self.assertEqual(self.reason(text), "yaml-unavailable")
            self.assertFalse(RP.yaml_available())        # what the framed start asks before any frame leg
        self.assertTrue(RP.yaml_available())

    def test_none_text(self):
        self.assertEqual(RP.none_text("block-missing"), "proposal:none(block-missing)")


class ValidationBase(F.FramedBase):
    """Real compose with fixed readiness evidence; a real frame route so its cycle exists."""

    def setUp(self):
        super().setUp()
        self.route, self.path = self.admitted()
        self.output = self.begin_cycle(self.path)
        self.cycle = P.list_cycle_records(self.root)[0]["cycle_id"]
        self.probes = 0

    def readiness(self):
        """Memoized like the runtime's probe: one probe serves every leg that needs evidence."""
        if not self.probes:
            self.probes = 1
            self.evidence = {"tuples": [T.nested("claude", "codex")],
                             "candidates": T.registered_headless()["candidates"]}
        return self.evidence

    def compile(self, leg, index=0):
        return R.compile_proposal_leg(leg, index, frame_route=self.route, frame_cycle_id=self.cycle,
                                      readiness=self.readiness)

    def tree(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file())


class EntryExecutionScopeTest(ValidationBase):
    def test_proposal_scope_is_optional_and_validated(self):
        proposal = {"legs": [LAB_SETUP], "entry_approvals": [], "execution_scope": "report"}
        facts = RP.validate_proposal(proposal, compile_leg=self.compile,
                                     start_approvals=R.route_start_approvals)
        self.assertEqual(facts["execution_scope"], "report")
        self.assertEqual(RP.validate_proposal({"legs": [LAB_SETUP], "entry_approvals": []}, compile_leg=self.compile,
                                              start_approvals=R.route_start_approvals)["execution_scope"], "complete")
        with self.assertRaises(RP.ProposalError):
            RP.validate_proposal({"legs": [LAB_SETUP], "entry_approvals": [], "execution_scope": "deploy"},
                                 compile_leg=self.compile, start_approvals=R.route_start_approvals)


class ProposalValidationTest(ValidationBase):
    def write_brief(self, legs, **kw):
        path = self.output / "shards/frame/direction-brief.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(brief(legs, **kw), encoding="utf-8")
        return path

    def evaluate(self, legs, **kw):
        path = self.write_brief(legs, **kw)
        return RP.evaluate_brief(path, root=self.root, node="frame", compile_leg=self.compile,
                                 start_approvals=R.route_start_approvals)

    def test_a164_5_partial_graphs_unit_overrides_and_shapes_compile_by_the_ordinary_rules(self):
        cases = {
            "code plan-execute-test-report": (CODE_STAGED, ["plan", "execute", "test", "report"]),
            "lab eval": ({"capability": "autopilot-lab", "mode": "eval", "shape": "staged",
                          "graph": ["eval-run", "metrics", "report"]}, ["eval-run", "metrics", "report"]),
            "unit override": ({"capability": "autopilot-code", "shape": "staged",
                               "graph": ["execute:dev/refactor", "test"]}, ["execute", "test"]),
        }
        for label, (leg, graph) in cases.items():
            with self.subTest(label):
                row = self.evaluate([leg])
                self.assertEqual(row["reason"], "valid", row)
                self.assertEqual([n for n in row["facts"]["legs"][0]["graph"]], graph)
        direct = self.evaluate([DIRECT])
        self.assertEqual(direct["facts"]["legs"][0], {"capability": "autopilot-code", "mode": "dev",
                                                      "shape": "direct", "graph": None, "intensity": "direct"})
        solo = self.evaluate([{"capability": "autopilot-code", "shape": "solo"}])
        self.assertEqual(solo["facts"]["legs"][0]["intensity"], "quick")

    def test_validation_writes_nothing_starts_nothing_and_records_no_route_chain_line(self):
        path = self.write_brief([CODE_STAGED, DIRECT, {"capability": "autopilot-code", "shape": "solo"}])
        before, rows = self.tree(), self.jobs.read_text()
        with patch_split(R, "_record_route_chain", side_effect=AssertionError("ledger line")), \
                patch_split(R, "_emit_compiled_route", side_effect=AssertionError("published")), \
                patch_split(R, "write_once", side_effect=AssertionError("written")), \
                mock.patch.object(P, "begin", side_effect=AssertionError("producer")), \
                mock.patch.object(P, "prepare_route_artifact_env", side_effect=AssertionError("producer env")), \
                mock.patch("work_start.start_work", side_effect=AssertionError("started")):
            row = RP.evaluate_brief(path, root=self.root, node="frame", compile_leg=self.compile,
                                    start_approvals=R.route_start_approvals)
        self.assertEqual(row["reason"], "valid", row)
        self.assertEqual(self.tree(), before)                      # not one file, route or ledger line appeared
        self.assertEqual(self.jobs.read_text(), rows)
        self.assertEqual(self.probes, 1)                           # one probe served every leg that needed evidence

    def test_the_compile_has_no_frame_nodes_and_none_of_the_frame_gate(self):
        for leg in (CODE_STAGED, {"capability": "autopilot-code", "shape": "staged"},
                    {"capability": "autopilot-code", "shape": "solo"}):
            with self.subTest(leg.get("graph") or leg["shape"]):
                route = self.compile(leg)
                self.assertFalse([n for n in route["nodes"] if R._frame_node(n)])
                self.assertNotIn("frame-review", route["human_gates"])
                self.assertFalse([b for b in route["human_gate_bindings"] if b["gate"] == "frame-review"])
                self.assertNotIn("route_plan", route)          # validating seals nothing

    def test_an_invalid_later_leg_ends_the_proposal_before_it_and_an_invalid_first_leg_makes_it_none(self):
        bad_graph = {"capability": "autopilot-code", "shape": "staged", "graph": ["test", "execute"]}   # order
        row = self.evaluate([DIRECT, bad_graph, dict(DIRECT)], approvals=[{"key": "full-run", "leg": 2, "question": "q"}])
        self.assertEqual(row["reason"], "valid", row)
        self.assertEqual([leg["shape"] for leg in row["proposal"]["legs"]], ["direct"])
        self.assertEqual((len(row["facts"]["legs"]), row["proposal"]["entry_approvals"]), (1, []))
        self.assertRegex(row["read_notes"][0], r"^leg-invalid:1:compose-graph-order:test-before-execute")
        self.assertEqual(row["read_notes"][1:], ["entry-approval-mismatch:full-run@2"])
        self.assertIsNone(self.evaluate([bad_graph, DIRECT])["proposal"])
        unknown = self.evaluate([{"capability": "autopilot-nope", "shape": "direct"}])
        self.assertRegex(unknown["reason"], r"^leg-invalid:0:compose-capability-unknown")
        mode = self.evaluate([{"capability": "autopilot-code", "mode": "nope", "shape": "direct"}])
        self.assertRegex(mode["reason"], r"^leg-invalid:0:compose-mode-unknown")
        unit = self.evaluate([{"capability": "autopilot-code", "shape": "staged", "graph": ["execute:qa/ml-debug"]}])
        self.assertRegex(unit["reason"], r"^leg-invalid:0:compose-unit-not-in-choices")
        tier = self.evaluate([{"capability": "autopilot-code", "shape": "direct", "intensity": "strong"}])
        self.assertEqual(tier["reason"], "valid")
        self.assertEqual(tier["facts"]["legs"][0]["intensity"], "direct")
        self.assertEqual(tier["read_notes"], ["ignored:legs[0].intensity:strong-for-direct"])
        for row in (bad_graph and self.evaluate([bad_graph]),):
            self.assertIsNone(row["proposal"])

    def test_incompatible_proposal_intensities_use_shape_defaults_with_notes(self):
        cases = (
            ({"capability": "autopilot-code", "shape": "direct", "intensity": "standard"}, "direct",
             "ignored:legs[0].intensity:standard-for-direct"),
            ({"capability": "autopilot-code", "shape": "direct", "intensity": "strong"}, "direct",
             "ignored:legs[0].intensity:strong-for-direct"),
            # solo carries quick, and standard and up where its kind declares a one-shot review (code does): a
            # proposal below what the form allows keeps its default (direct is no solo intensity).
            ({"capability": "autopilot-code", "shape": "solo", "intensity": "direct"}, "quick",
             "ignored:legs[0].intensity:direct-for-solo"),
            ({"capability": "autopilot-code", "shape": "staged", "intensity": "quick", "graph": ["execute"]},
             "standard", "ignored:legs[0].intensity:quick-for-staged"),
            ({"capability": "autopilot-code", "shape": "staged", "intensity": "direct", "graph": ["execute"]},
             "standard", "ignored:legs[0].intensity:direct-for-staged"),
        )
        for leg, effective, note in cases:
            with self.subTest(shape=leg["shape"], intensity=leg["intensity"]):
                row = self.evaluate([leg])
                self.assertEqual(row["reason"], "valid", row)
                self.assertEqual(row["facts"]["legs"][0]["intensity"], effective)
                self.assertEqual(row["read_notes"], [note])
        for kept in ("strong", "thorough", "adversarial"):
            solo_up = self.evaluate([{"capability": "autopilot-code", "shape": "solo", "intensity": kept}])
            self.assertEqual((solo_up["reason"], solo_up["facts"]["legs"][0]["intensity"], solo_up.get("read_notes", [])),
                             ("valid", kept, []))
        solo_standard = self.evaluate([{"capability": "autopilot-code", "shape": "solo", "intensity": "standard"}])
        self.assertEqual(solo_standard["reason"], "valid", solo_standard)
        self.assertEqual(solo_standard["facts"]["legs"][0]["intensity"], "standard")
        self.assertEqual(solo_standard.get("read_notes", []), [])
        staged_strong = self.evaluate([{"capability": "autopilot-code", "shape": "staged", "intensity": "strong",
                                        "graph": ["execute"]}])
        self.assertEqual(staged_strong["reason"], "valid", staged_strong)
        self.assertEqual(staged_strong["facts"]["legs"][0]["intensity"], "strong")
        self.assertEqual(staged_strong.get("read_notes", []), [])
        unknown = self.evaluate([{"capability": "autopilot-code", "shape": "direct", "intensity": "ultra"}])
        self.assertRegex(unknown["reason"], r"^leg-invalid:0:invalid intensity")

    def test_normalized_intensity_survives_interview_and_next_leg_compile(self):
        row = self.evaluate([{"capability": "autopilot-code", "shape": "direct", "intensity": "strong"}])
        normalized = row["proposal"]
        self.assertEqual(normalized["legs"][0]["intensity"], "direct")
        repeated = self.evaluate([{"capability": "autopilot-code", "shape": "direct", "intensity": "strong"}])
        self.assertTrue(RP.same_proposal(normalized, repeated["proposal"]))
        next_args = RP.leg_arguments(normalized["legs"][0])
        compiled = self.compile(next_args)
        self.assertEqual(compiled["effective_intensity"], "direct")

    def test_a_readiness_probe_that_fails_makes_the_leg_none_not_an_error(self):
        def broken():
            raise ValueError("compose-readiness-unavailable:no harness")
        path = self.output / "shards/frame/direction-brief.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(brief([CODE_STAGED]), encoding="utf-8")
        compile_leg = lambda leg, index: R.compile_proposal_leg(
            leg, index, frame_route=self.route, frame_cycle_id=self.cycle, readiness=broken)
        row = RP.evaluate_brief(path, root=self.root, node="frame", compile_leg=compile_leg,
                                start_approvals=R.route_start_approvals)
        self.assertRegex(row["reason"], r"^leg-invalid:0:compose-readiness-unavailable")

    def test_entry_approvals_are_reconciled_with_the_parts_the_legs_carry(self):
        ok = self.evaluate([LAB_SETUP], approvals=[{"key": "full-run", "leg": 0, "question": "run-ok"}])
        self.assertEqual(ok["reason"], "valid", ok)
        self.assertEqual([(a["leg"], a["start_approval"], a["part"]) for a in ok["facts"]["start_approvals"]],
                         [(0, "full-run", "autopilot-lab:full-run")])
        # A row for a part its leg does not carry is left out and named; the proposal stays valid.
        wrong_leg = self.evaluate([DIRECT, LAB_SETUP], approvals=[{"key": "full-run", "leg": 0, "question": "q"}])
        self.assertEqual((wrong_leg["reason"], wrong_leg["proposal"]["entry_approvals"]), ("valid", []))
        self.assertEqual(wrong_leg["read_notes"], ["entry-approval-mismatch:full-run@0"])
        absent = self.evaluate([CODE_STAGED], approvals=[{"key": "deploy", "leg": 0, "question": "q"}])
        self.assertEqual(absent["read_notes"], ["entry-approval-mismatch:deploy@0"])
        # No approval is asked for: the proposal is valid and the decision gates it later.
        bare = self.evaluate([LAB_SETUP])
        self.assertEqual(bare["reason"], "valid")
        self.assertEqual(len(bare["facts"]["start_approvals"]), 1)

    def test_a_borrowed_full_run_part_shows_its_approval(self):
        borrowed = {"capability": "autopilot-code", "shape": "staged",
                    "graph": ["execute", "autopilot-lab:smoke", "autopilot-lab:full-run", "report"]}
        row = self.evaluate([borrowed], approvals=[{"key": "full-run", "leg": 0, "question": "q"}])
        self.assertEqual(row["reason"], "valid", row)
        self.assertEqual([a["part"] for a in row["facts"]["start_approvals"]], ["autopilot-lab:full-run"])
        self.assertEqual(R.declared_start_approvals(row["proposal"]["legs"][0]),
                         [("full-run", "autopilot-lab:full-run")])

    def test_equality_follows_normalized_legs_and_approval_scope_not_wording(self):
        first = self.evaluate([CODE_STAGED], summary="One wording")
        second = self.evaluate([{**CODE_STAGED, "why": "another reason"}], summary="Another wording")
        third = self.evaluate([{**CODE_STAGED, "graph": ["plan", "execute", "test"]}])
        self.assertTrue(RP.proposals_equal([first, second]))
        self.assertTrue(RP.wording_differs([first, second]))
        self.assertFalse(RP.proposals_equal([first, third]))
        none = self.evaluate([{"capability": "nope", "shape": "direct"}])
        self.assertFalse(RP.proposals_equal([first, none]))
        self.assertFalse(RP.wording_differs([first, none]))
        self.assertTrue(RP.same_proposal(first["proposal"], second["proposal"]))
        self.assertFalse(RP.same_proposal(first["proposal"], third["proposal"]))
        # D11: an interview may copy either form the review shows -- the brief's own legs or their compiled legs
        refine = self.evaluate([{"capability": "autopilot-refine", "shape": "staged", "graph": ["review", "transaction"]},
                                {"capability": "autopilot-code", "shape": "staged", "graph": ["execute:dev/refactor", "test"]}])
        shown = refine["facts"]["legs"]
        self.assertEqual([(leg["mode"], leg["intensity"], leg["graph"]) for leg in shown],
                         [("default", "standard", ["review", "transaction"]), ("dev", "standard", ["execute", "test"])])
        self.assertFalse(RP.same_proposal(refine["proposal"], {"legs": shown}))     # exact compare: the D11 ending
        self.assertTrue(RP.same_proposal(refine["proposal"], {"legs": shown}, resolved=shown))
        self.assertTrue(RP.same_proposal(refine["proposal"], refine["proposal"], resolved=shown))
        for index, change in ((0, {"capability": "autopilot-draft"}), (0, {"mode": "dev"}), (1, {"mode": "debug"}),
                              (0, {"shape": "solo"}), (0, {"graph": ["review"]}), (1, {"graph": ["execute:qa/ml-debug", "test"]}),
                              (0, {"intensity": "strong"})):
            with self.subTest(index=index, change=change):
                legs = [dict(leg) for leg in shown]
                legs[index].update(change)
                self.assertFalse(RP.same_proposal(refine["proposal"], {"legs": legs}, resolved=shown))
        # a copy is one of the two complete legs, never a per-key blend of them
        for index in (0, 1):
            with self.subTest(index=index, blend="own+resolved"):
                own = refine["proposal"]["legs"][index]
                differing = [key for key in RP._LEG_KEYS if own.get(key) != shown[index].get(key)]
                self.assertGreaterEqual(len(differing), 2, differing)
                for key in differing:
                    blend = [dict(leg) for leg in shown]
                    blend[index][key] = own.get(key)
                    self.assertFalse(RP.same_proposal(refine["proposal"], {"legs": blend}, resolved=shown), key)
        pure = [dict(own) for own in refine["proposal"]["legs"]]
        self.assertTrue(RP.same_proposal(refine["proposal"], {"legs": pure}, resolved=shown))   # all own: still matches
        pure[1] = dict(shown[1])
        self.assertTrue(RP.same_proposal(refine["proposal"], {"legs": pure}, resolved=shown))   # one leg each: still matches
        self.assertFalse(RP.same_proposal(refine["proposal"], {"legs": shown[:1]}, resolved=shown))   # leg count
        self.assertFalse(RP.same_proposal(refine["proposal"], {"legs": shown + shown[:1]}, resolved=shown))
        # an omitted mode/intensity equals its explicit default once compiled
        implicit = self.evaluate([{"capability": "autopilot-code", "shape": "staged", "graph": ["execute", "test"]}])
        explicit = self.evaluate([{"capability": "autopilot-code", "mode": "dev", "shape": "staged",
                                   "graph": ["execute", "test"], "intensity": "standard"}])
        self.assertTrue(RP.proposals_equal([implicit, explicit]))


class FirstLegInputsTest(ValidationBase):
    """A164-12: a leg's brief inputs come from the frame cycle, which stays open and unchanged."""

    CANONICAL = ("shards/frame/direction-brief.md", "shards/frame-alternative/direction-brief.md")

    def test_a164_12_each_capability_reads_the_frame_cycles_two_briefs_without_copying_them(self):
        F.FramedBase.write_frame_outputs(self.output)
        before = self.tree()
        cases = (("autopilot-code", None, "plan", self.CANONICAL),
                 ("autopilot-draft", "doc", "material-strategy", self.CANONICAL),
                 ("autopilot-refine", None, "review", self.CANONICAL),
                 ("autopilot-design", None, "refs", (
                     "designs/01_refs/frame/direction-brief.md",
                     "designs/01_refs/frame-alternative/direction-brief.md")),
                 ("autopilot-spec", "api", "research", (
                     "spec/_internal/research/frame/direction-brief.md",
                     "spec/_internal/research/frame-alternative/direction-brief.md")))
        for capability, mode, consumer, names in cases:
            with self.subTest(capability):
                route = self.compile({"capability": capability, "mode": mode, "shape": "staged", "graph": None,
                                      "intensity": None})
                node = next(n for n in route["nodes"] if n["id"] == consumer)
                self.assertEqual(sorted(node["input_sources"]), sorted(names))
                for name, source in node["input_sources"].items():
                    self.assertEqual(source["cycle_id"], self.cycle)
                    self.assertTrue(source["path"].endswith(self.CANONICAL[names.index(name)]), source)
                    self.assertTrue((self.root / source["path"]).is_file())
                self.assertEqual(route["parent_cycle_id"], self.cycle)
                self.assertFalse([n for n in route["nodes"] if R._frame_node(n)])
        self.assertEqual(self.tree(), before)                      # nothing was copied anywhere
        self.assertEqual(P.read_cycle_record(self.root, self.cycle)["state"], "open")   # an open parent: a link only

    def test_a_leg_that_needs_no_brief_gets_no_source_and_a_missing_brief_leaves_the_input_out(self):
        route = self.compile({"capability": "autopilot-code", "mode": None, "shape": "staged",
                              "graph": ["execute", "test"], "intensity": None})
        self.assertFalse([n["id"] for n in route["nodes"] if n.get("input_sources")])
        gone = self.compile({"capability": "autopilot-code", "mode": None, "shape": "staged", "graph": None,
                             "intensity": None})        # the frame outputs were never written in this fixture
        self.assertFalse([n["id"] for n in gone["nodes"] if n.get("input_sources")])


class PlanFixture(S.StartBase):
    """A real decision record (two legs) produced by the real flow, for the `--route-plan` tests."""

    LEGS = [DIRECT, {"capability": "autopilot-code", "shape": "staged", "graph": ["execute", "test", "report"]}]

    def setUp(self):
        super().setUp()
        self.legs = self.LEGS
        self.set_briefs(self.legs, self.legs)
        self.set_interview({"legs": self.legs})
        self.first = self.settle()
        self.decision_path = self.record_path()
        self.record_data = self.record()

    def binding(self, index=0):
        return RP.read_route_plan(f"{self.decision_path}#{index}", self.root)


class LaterAndItemsTest(S.StartBase):
    """`later` reaches the sealed leg plan; the items files merge into one reading of the leg's `done_when`."""

    PLANNED = {**CODE_STAGED, "done_when": ["the abort tests pass", "latency report written"]}

    STAGED_PLAN = {**PLANNED, "graph": ["plan", "plan-check", "execute", "impl-review", "test", "report"]}

    def start_leg(self, later, planned=None):
        planned = planned or self.PLANNED
        self.set_briefs([planned], [planned], later=later)
        self.set_interview({"legs": [planned], **({"later": later} if later else {})})
        self.settle()
        (path,) = self.leg_routes()
        return json.loads(path.read_text(encoding="utf-8"))

    def write(self, artifact, route, items, **extra):
        RP.leg_items_path(artifact).write_text(json.dumps(
            {"schema": RP.LEG_ITEMS_SCHEMA, "route_id": route["route_id"], "node": "test", "attempt_id": "att-1",
             "items": [{"id": i, "state": state} for i, state in items], **extra}), encoding="utf-8")

    def test_the_sealed_leg_plan_carries_later_and_a_plan_without_it_is_unchanged(self):
        route = self.start_leg(["a result left out", "another"])
        self.assertEqual(RP.leg_plan(route)["later"], ["a result left out", "another"])
        self.assertEqual(self.record()["decision"]["proposal"]["later"], ["a result left out", "another"])
        self.tearDown()
        self.setUp()
        plain = self.start_leg(None)
        self.assertEqual(RP.leg_plan(plain)["later"], [])
        self.assertNotIn("later", self.record()["decision"]["proposal"])

    def test_the_items_reading_names_each_id_state_and_the_summary_reading_merges_files(self):
        route = self.start_leg(None)
        artifact = self.root / "test-report.md"
        self.write(artifact, route, [("d1", "met")])                                  # d2 left out
        reading = RP.read_leg_items(route, artifact)
        self.assertEqual((reading["unmet"], reading["states"]), (["d2"], {"d1": "met", "d2": "unknown"}))
        states = RP.leg_item_states(route, [reading])
        # The older reading counts the id the file left out as unmet; the summary reading as unconfirmed.
        self.assertEqual((states["unmet"], states["unconfirmed"], states["ids"]), ([], ["d2"], ["d1", "d2"]))
        self.assertEqual(states["texts"], {"d1": "the abort tests pass", "d2": "latency report written"})
        self.write(artifact, route, [("d1", "met"), ("d2", "unmet")])
        unmet = RP.read_leg_items(route, artifact)
        other = {**unmet, "states": {"d1": "unknown", "d2": "met"}}
        merged = RP.leg_item_states(route, [unmet, other])                             # unmet wins, then met
        self.assertEqual((merged["unmet"], merged["unconfirmed"]), (["d2"], []))
        self.assertEqual(RP.leg_item_states(route, [{**unmet, "states": {"d1": "met", "d2": "met"}}])["unmet"], [])
        self.assertIsNone(RP.leg_item_states(route, []))
        self.assertIsNone(RP.leg_item_states(route, [{"ids": ["d1"], "unmet": ["d1"]}]))       # no `states`: not read

    def marker(self, route, node, evidence, **fields):
        import capability_route_base as base
        directory = base.completion_dir(route["route_id"], jobs=self.jobs)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{node}.json").write_text(json.dumps(
            {"node_id": node, "attempt_id": "att-1", "evidence": {"path": str(evidence), "sha256": "x"}, **fields}),
            encoding="utf-8")

    def test_the_summary_reading_takes_a_current_stage_files_only_for_its_own_node_and_attempt(self):
        route = self.start_leg(None)
        node = next(n["id"] for n in route["nodes"] if str(n.get("unit") or "").startswith("qa/"))
        owner_report, evidence = self.root / "final_report.md", self.root / "stage-report.md"
        owner_report.write_text("r\n", encoding="utf-8")
        evidence.write_text("e\n", encoding="utf-8")
        self.assertIsNone(RP.route_leg_items(route, owner_report, jobs=self.jobs))              # nothing to read
        self.write(evidence, route, [("d1", "met"), ("d2", "unmet")], node=node)
        self.marker(route, node, evidence)
        read = RP.route_leg_items(route, owner_report, jobs=self.jobs)
        self.assertEqual((read["unmet"], read["unconfirmed"]), (["d2"], []))
        self.write(evidence, route, [("d1", "met"), ("d2", "unmet")], node=node, attempt_id="att-other")
        self.assertIsNone(RP.route_leg_items(route, owner_report, jobs=self.jobs))              # another attempt
        self.write(evidence, route, [("d1", "met"), ("d2", "unmet")], node="somewhere-else")
        self.assertIsNone(RP.route_leg_items(route, owner_report, jobs=self.jobs))              # another node
        self.write(evidence, route, [("d1", "met"), ("d2", "unmet")], node=node)
        self.marker(route, node, evidence, state="superseded-by-upstream-revision")
        self.assertIsNone(RP.route_leg_items(route, owner_report, jobs=self.jobs))              # an old PASS
        self.marker(route, node, self.root / "gone.md")
        self.assertIsNone(RP.route_leg_items(route, owner_report, jobs=self.jobs))              # unreadable evidence
        # The owner's own file and a stage's file are read together; one unmet id is enough.
        self.write(owner_report, route, [("d1", "met"), ("d2", "met")], node="owner", attempt_id="att-9")
        self.marker(route, node, evidence)
        merged = RP.route_leg_items(route, owner_report, jobs=self.jobs)
        self.assertEqual((merged["unmet"], merged["unconfirmed"]), (["d2"], []))

    def stage_files(self, route, early_states, late_states):
        qa = [n for n in route["nodes"] if str(n.get("unit") or "").startswith("qa/")]
        early = next(n for n in qa if n["unit"] == "qa/plan-review")
        late = next(n for n in qa if n["unit"] == "qa/test")
        for node, states in ((early, early_states), (late, late_states)):
            evidence = self.root / f"{node['id']}-report.md"
            evidence.write_text("r\n", encoding="utf-8")
            self.write(evidence, route, list(states.items()), node=node["id"])
            self.marker(route, node["id"], evidence)
        owner_report = self.root / "final_report.md"
        owner_report.write_text("## 검증\n- 시험 통과\n\n## 남은 것\n- 없음\n", encoding="utf-8")
        return owner_report

    def summary(self, route, owner_report):
        import dispatch_terminal_commit as DTC
        self.slots = getattr(self, "slots", 0) + 1                  # the summary is sealed once per slot
        slot = self.root / f"slot-{self.slots}"
        slot.mkdir()
        request = SimpleNamespace(jobs=str(self.jobs), owner_attempt_id="att-owner", route_file="")
        DTC._seal_completion_summary(request, route, owner_report, slot)
        return (slot / "completion-summary.md").read_text(encoding="utf-8")

    def test_the_plan_review_reading_does_not_decide_but_the_verification_stage_does(self):
        route = self.start_leg(None, planned=self.STAGED_PLAN)
        owner_report = self.stage_files(route, {"d1": "unmet", "d2": "unmet"}, {"d1": "met", "d2": "met"})
        read = RP.route_leg_items(route, owner_report, jobs=self.jobs)
        self.assertEqual((read["unmet"], read["unconfirmed"]), ([], []))
        text = self.summary(route, owner_report)
        self.assertIn("결과: 완료", text)
        self.assertNotIn("미충족", text)
        owner_report = self.stage_files(route, {"d1": "unmet", "d2": "unmet"}, {"d1": "met", "d2": "unmet"})
        text = self.summary(route, owner_report)
        self.assertIn("실패·못 한 것 있음", text)
        self.assertIn("d2 미충족", text)
        self.assertNotIn("d1 미충족", text)

    def test_a_plan_review_reading_alone_is_not_read(self):
        route = self.start_leg(None, planned=self.STAGED_PLAN)
        qa = next(n for n in route["nodes"] if n.get("unit") == "qa/plan-review")
        evidence = self.root / "plan-review-report.md"
        evidence.write_text("r\n", encoding="utf-8")
        self.write(evidence, route, [("d1", "unmet"), ("d2", "unmet")], node=qa["id"])
        self.marker(route, qa["id"], evidence)
        owner_report = self.root / "final_report.md"
        owner_report.write_text("r\n", encoding="utf-8")
        self.assertIsNone(RP.route_leg_items(route, owner_report, jobs=self.jobs))


    def test_a_malformed_items_file_reads_as_unconfirmed_but_another_routes_or_a_missing_file_is_left_out(self):
        route = self.start_leg(None, planned=self.STAGED_PLAN)
        owner_report = self.root / "final_report.md"
        owner_report.write_text("## 검증\n- 시험 통과\n\n## 남은 것\n- 없음\n", encoding="utf-8")
        sidecar = RP.leg_items_path(owner_report)
        good = {"schema": RP.LEG_ITEMS_SCHEMA, "route_id": route["route_id"], "node": "owner", "attempt_id": "att-9",
                "items": [{"id": "d1", "state": "met"}, {"id": "d2", "state": "met"}]}
        self.assertIsNone(RP.route_leg_items(route, owner_report, jobs=self.jobs))              # no file: no reading
        self.assertIn("결과: 완료", self.summary(route, owner_report))
        for label, body in (
                ("not json", "{ not json"),
                ("wrong state", {**good, "items": [{"id": "d1", "state": "met"}, {"id": "d2", "state": "done"}]}),
                ("unsealed id", {**good, "items": [{"id": "d1", "state": "met"}, {"id": "zz", "state": "met"}]}),
                ("other schema", {**good, "schema": "other"})):
            with self.subTest(label):
                sidecar.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
                self.assertIsNone(RP.read_leg_items(route, owner_report))                       # the older reading is as it was
                read = RP.route_leg_items(route, owner_report, jobs=self.jobs)
                self.assertEqual((read["unmet"], read["unconfirmed"]), ([], ["d1", "d2"]))
                self.assertIn("확인 안 된 완료 조건 있음", self.summary(route, owner_report))
        sidecar.write_text(json.dumps({**good, "route_id": "rt-someotherroute0"}), encoding="utf-8")
        self.assertIsNone(RP.route_leg_items(route, owner_report, jobs=self.jobs))              # an older route's file
        self.assertIn("결과: 완료", self.summary(route, owner_report))
        sidecar.write_text(json.dumps(good), encoding="utf-8")
        self.assertEqual(RP.route_leg_items(route, owner_report, jobs=self.jobs)["unconfirmed"], [])
        # The verification stage's file is read the same way; a malformed one is not "no file".
        evidence = self.root / "test-report.md"
        evidence.write_text("e\n", encoding="utf-8")
        node = next(n["id"] for n in route["nodes"] if n.get("unit") == "qa/test")
        RP.leg_items_path(evidence).write_text("{ not json", encoding="utf-8")
        self.marker(route, node, evidence)
        sidecar.unlink()
        read = RP.route_leg_items(route, owner_report, jobs=self.jobs)
        self.assertEqual((read["unmet"], read["unconfirmed"]), ([], ["d1", "d2"]))
        sidecar.write_text(json.dumps(good), encoding="utf-8")                                  # a good owner reading still confirms
        self.assertEqual(RP.route_leg_items(route, owner_report, jobs=self.jobs)["unconfirmed"], [])


class NonGitDocumentPlanTest(PlanFixture):
    """Synthetic coordination plan; no contributor or model process is launched."""

    def readiness(self, frame_route, jobs):
        return {"tuples": [{**T.nested("claude", "codex"), "checked_worktree": frame_route["cwd"]}],
                "candidates": T.registered_headless()["candidates"]}

    def setUp(self):
        project = tempfile.TemporaryDirectory(prefix="joint-report-project-")
        self.addCleanup(project.cleanup)
        self.project = Path(project.name).resolve()
        self.LEGS = [
            {"capability": "analyze-project", "mode": "doc", "shape": "staged", "graph": ["analyze"],
             "why": "Inspect source materials", "hands_over": ["material inventory with source references"]},
            {"capability": "autopilot-draft", "mode": "doc", "shape": "staged",
             "graph": ["material-strategy", "strategy-review"], "why": "Outline and writer assignments",
             "hands_over": ["approved outline; writer responsibilities; draft deadline before integration deadline"]},
            {"capability": "autopilot-draft", "mode": "doc", "shape": "direct",
             "why": "Collect individual drafts and integrate the project report with the format tool",
             "parallel": ["writer A chapter", "writer B chapter", "writer C chapter"],
             "done_when": ["Every expected writer contribution is received", "report.md contains the integrated draft"],
             "verify": "Check the integrated document, not just successful format-tool execution",
             "hands_over": ["report.md path and content version; unresolved evidence references"]},
            {"capability": "autopilot-draft", "mode": "doc", "shape": "staged",
             "graph": ["quality-review", "fact-verify"], "why": "Review the integrated report",
             "done_when": ["Review covers the integrated document and all writer contributions"]},
        ]
        self.LEGS = [{**leg, "cwd": str(self.project)} for leg in self.LEGS]
        super().setUp()

    def test_materials_outline_drafts_integration_review_survive_the_approved_non_git_plan(self):
        import work_start as W
        self.assertNotEqual(self.record_data["decision"]["selected"], "none", self.record_data["decision"])
        routes = []
        parent = self.record_data["decision"]["frame_route"]["cycle_id"]
        for index, leg in enumerate(self.LEGS):
            args = RP.leg_arguments(leg)
            route = R.compose_route(**args, slug=f"joint-report-{index}",
                artifact_root=self.root, spec_read="fixture", campaign_key="framed-key",
                parent_cycle_id=parent, route_plan=self.binding(index),
                dispatch_evidence={"tuples": [{**T.nested("claude", "codex"), "checked_worktree": str(self.project)}]},
                registered_headless_evidence=T.registered_headless(),
                work_request={"text": "Coordinate the joint report from materials to review", "owner_harness": None})
            routes.append(route)
            R.verify_route(route, self.project)
            self.assertEqual(route["source_commit"], "unversioned")
            self.assertEqual(route["cwd"], str(self.project))
            self.assertEqual(RP.leg_plan(route)["leg"]["why"], leg["why"])
        self.assertEqual([route["capability"] for route in routes], ["analyze-project"] + ["autopilot-draft"] * 3)
        self.assertEqual(routes[1]["composed_recipe"]["compose"]["graph"], ["material-strategy", "strategy-review"])
        self.assertIn("material-strategy-alternative", [node["id"] for node in routes[1]["nodes"]])
        self.assertEqual(routes[3]["composed_recipe"]["compose"]["graph"], ["quality-review", "fact-verify"])
        path = Path(S.L.admit_runtime_route(self.root, routes[2]).route_file)
        receipt = W.start_work(routes[2], path, self.jobs,
                               run=mock.Mock(side_effect=AssertionError("no model launch")))
        self.assertEqual(receipt["required_action"], "execute-inline")
        self.assertIn("writer C chapter", receipt["task"])
        self.assertIn("Every expected writer contribution is received", receipt["task"])
        self.assertIn("writer responsibilities", receipt["task"])
        self.assertIn("content version", receipt["task"])
        projected = RP.project_next_leg(routes[2], parent)
        self.assertEqual(projected["index"], 3)
        self.assertEqual(projected["leg"]["graph"], ["quality-review", "fact-verify"])
        self.assertFalse((self.project / ".git").exists())
        self.assertFalse(list(self.project.parent.glob(self.project.name + "-wt*")))


class FieldPlanTest(PlanFixture):
    """A frame proposal names a leg's field (`field_source=frame`); without one, the proposed kind's."""

    LEGS = [{"capability": "autopilot-draft", "mode": "doc", "field": "admin", "shape": "direct",
             "why": "fill in the form the office sent"},
            {"capability": "autopilot-code", "shape": "staged", "graph": ["execute", "test", "report"]}]

    def leg(self, index, **kw):
        leg = self.record_data["decision"]["proposal"]["legs"][index]
        arguments = dict(**RP.leg_arguments(leg), slug=f"field-leg{index}", cwd=R.ROOT, artifact_root=self.root,
                         spec_read="fixture", campaign_key="framed-key",
                         parent_cycle_id=self.record_data["decision"]["frame_route"]["cycle_id"],
                         dispatch_evidence={"tuples": [T.nested("claude", "codex")]},
                         registered_headless_evidence=T.registered_headless(),
                         work_request={"text": "do it", "owner_harness": None}, route_plan=self.binding(index))
        arguments.update(kw)
        return R.compose_route(**arguments)

    def test_a_proposed_field_or_the_proposed_kinds_field_is_recorded_as_frame(self):
        self.assertEqual(self.record_data["decision"]["proposal"]["legs"][0]["field"], "admin")
        first = self.leg(0)
        self.assertEqual((first["capability"], first["field"], first["field_source"]),
                         ("autopilot-draft", "admin", "frame"))
        R.verify_route(json.loads(json.dumps(first)), R.ROOT)
        second = self.leg(1)
        self.assertEqual((second["capability"], second["field"], second["field_source"]),
                         ("autopilot-code", "code", "frame"))
        # A field typed beside the plan reference is the person's own choice.
        typed = self.leg(1, field="docs")
        self.assertEqual((typed["field"], typed["field_source"]), ("docs", "explicit"))
        # The printed next-leg command carries no --field, so the leg's own field stays `frame`.
        argv = RP.compose_argv(self.record_data["decision"]["proposal"]["legs"][0],
                               context={"cwd": str(R.ROOT), "artifact_root": str(self.root), "prompt_file": "t.md"},
                               route_plan_arg="r.json#0", parent_cycle="c", slug="s")
        self.assertNotIn("--field", argv)


class RoutePlanArgumentTest(PlanFixture):
    def test_the_argument_reads_a_selected_record_and_its_leg(self):
        binding = self.binding(1)
        self.assertEqual((binding["index"], binding["leg"]["shape"]), (1, "staged"))
        self.assertEqual(binding["digest"], self.record_data["digest"])
        self.assertEqual(binding["decision"], self.decision_path.relative_to(self.root).as_posix())
        self.assertEqual(RP.sealed_form(binding), {"decision": binding["decision"], "digest": binding["digest"], "index": 1})
        relative = RP.read_route_plan(f"{binding['decision']}#0", self.root)
        self.assertEqual(relative["digest"], binding["digest"])

    def test_an_unreadable_record_or_index_is_a_reason_never_a_crash(self):
        for label, argument in (("no separator", str(self.decision_path)), ("index out of range", f"{self.decision_path}#2"),
                                ("not a number", f"{self.decision_path}#x"), ("missing file", f"{self.root}/nope.json#0"),
                                ("outside the root", f"{HERE / 'route_plan.py'}#0")):
            with self.subTest(label), self.assertRaises(ValueError):
                RP.read_route_plan(argument, self.root)
        bad = self.root / "bad.json"
        bad.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            RP.read_route_plan(f"{bad}#0", self.root)

    def test_a_none_record_is_not_a_route_plan(self):
        none = RP.build_record(RP.none_decision(frame_route=self.record_data["decision"]["frame_route"],
                                                briefs=self.record_data["decision"]["briefs"],
                                                intent=self.record_data["decision"]["intent"]))
        path = self.root / "none-record.json"
        path.write_bytes(RP.render(none))
        with self.assertRaisesRegex(ValueError, "route-plan-invalid:none"):
            RP.read_route_plan(f"{path}#0", self.root)

    def test_the_sealed_field_is_format_checked_only(self):
        good = RP.sealed_form(self.binding())
        self.assertEqual(RP.validate_sealed(good), good)
        self.assertEqual(RP.validate_sealed({**good, "decision": str(self.decision_path)})["decision"], str(self.decision_path))
        for bad in ({**good, "index": 4}, {**good, "digest": "md5:x"},
                    {**good, "decision": "../x"}, {"decision": good["decision"]}, "x", {**good, "extra": 1}):
            with self.subTest(bad), self.assertRaises(ValueError):
                RP.validate_sealed(bad)

    def test_absolute_record_in_another_root_keeps_its_binding_and_never_adds_frames(self):
        other = self.root / "another-artifact-root"
        other.mkdir()
        before = self.decision_path.read_bytes()
        binding = RP.read_route_plan(f"{self.decision_path}#0", other)
        self.assertEqual(binding["decision"], str(self.decision_path))
        route = R.compose_route(capability=None, capability_mode=None, shape="framed", graph=None,
                                cwd=str(R.ROOT), artifact_root=str(other), slug="cross-root-leg", route_plan=binding,
                                campaign_key="fixture", spec_read="fixture")
        R.verify_route(route)
        self.assertFalse([n for n in route["nodes"] if R._frame_node(n)])
        self.assertEqual(RP.validate_sealed(route["route_plan"]), RP.sealed_form(binding))
        self.assertEqual(self.decision_path.read_bytes(), before)
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_DISPATCH_")}
        cli = subprocess.run([sys.executable, str(HERE / "capability-route.py"), "compose", "--explain",
                              "--route-plan", f"{self.decision_path}#0", "--artifact-root", str(other),
                              "--cwd", str(R.ROOT), "--campaign-key", "fixture", "--spec-read", "fixture"],
                             text=True, capture_output=True, env=env)
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout)["shape"], "direct")
        self.assertFalse([n for n in json.loads(cli.stdout)["nodes"] if n["id"].startswith("frame")])
        with self.assertRaisesRegex(ValueError, "route-plan-invalid:path"):
            RP.read_route_plan(f"../{self.decision_path.relative_to(self.root)}#0", other)

    def test_display_plan_is_the_capability_order_with_adjacent_repeats_shown_once(self):
        self.assertEqual(RP.display_plan([{"capability": "autopilot-code"}, {"capability": "autopilot-code"},
                                          {"capability": "audit"}, {"capability": "autopilot-lab"}]),
                         ["code", "audit", "lab"])


class RoutePlanCompileTest(PlanFixture):
    def leg(self, **kw):
        arguments = dict(capability="autopilot-code", capability_mode=None, shape="staged", graph=None,
                         slug="plan-leg", cwd=R.ROOT, artifact_root=self.root, spec_read="fixture",
                         campaign_key="framed-key", parent_cycle_id=self.record_data["decision"]["frame_route"]["cycle_id"],
                         dispatch_evidence={"tuples": [T.nested("claude", "codex")]},
                         registered_headless_evidence=T.registered_headless(),
                         work_request={"text": "do it", "owner_harness": None})
        arguments.update(kw)
        return R.compose_route(**arguments)

    def test_a164_5_a_staged_graph_is_compiled_as_given_without_frames_and_seals_the_reference(self):
        route = self.leg(graph="execute,test,report", route_plan=self.binding(1))
        self.assertEqual(route["route_plan"], RP.sealed_form(self.binding(1)))
        self.assertEqual([n["id"] for n in route["nodes"]], ["execute", "test", "report"])
        verified = R.verify_route(json.loads(json.dumps(route)), R.ROOT)
        self.assertEqual(verified["route_plan"]["index"], 1)

    def test_a_staged_route_without_a_graph_is_the_recipe_order_minus_frame_nodes(self):
        with patch_split(R, "DECIDED_SHAPES", ()):     # the recipe as sealed before decided shapes
            framed_recipe = self.leg()
        plain = self.leg()
        planned = self.leg(route_plan=self.binding(1))
        self.assertIn("frame", [n["id"] for n in framed_recipe["nodes"]])
        ids = [n["id"] for n in planned["nodes"]]
        self.assertEqual(ids, [i for i in [n["id"] for n in framed_recipe["nodes"]] if i not in ("frame", "frame-alternative")])
        self.assertEqual([n["id"] for n in plain["nodes"]], ids)        # a decided staged route: the same order
        self.assertEqual(planned["composed"], True)
        self.assertNotIn("frame-review", planned["human_gates"])
        self.assertEqual(planned["nodes"][0]["depends_on"], [])
        R.verify_route(json.loads(json.dumps(planned)), R.ROOT)
        self.assertNotIn("route_plan", plain)                     # no field on a route that has no plan

    def test_a_capability_with_no_frame_keeps_its_preset_when_planned(self):
        lab = dict(capability="autopilot-lab", capability_mode="setup")
        plain = self.leg(**lab)
        planned = self.leg(**lab, route_plan=self.binding(1))
        self.assertNotIn("composed", planned)
        self.assertEqual([n["id"] for n in planned["nodes"]], [n["id"] for n in plain["nodes"]])
        self.assertEqual(planned["route_plan"]["index"], 1)
        R.verify_route(json.loads(json.dumps(planned)), R.ROOT)

    def test_a_solo_route_runs_its_one_shot_without_the_quick_frame_bootstrap(self):
        with patch_split(R, "DECIDED_SHAPES", ()):
            self.assertEqual([n["id"] for n in self.leg(shape="solo")["nodes"]], ["frame", "frame-alternative", "one-shot"])
        plain = self.leg(shape="solo")
        planned = self.leg(shape="solo", route_plan=self.binding(1))
        self.assertEqual([n["id"] for n in plain["nodes"]], ["one-shot"])
        R.verify_route(json.loads(json.dumps(plain)), R.ROOT)
        self.assertEqual([n["id"] for n in planned["nodes"]], ["one-shot"])
        self.assertEqual(planned["nodes"][0]["depends_on"], [])
        self.assertNotIn("frame-review", planned["human_gates"])
        self.assertEqual(planned["human_gate_bindings"], [])
        R.verify_route(json.loads(json.dumps(planned)), R.ROOT)

    def test_a_direct_route_keeps_its_inline_shape_and_seals_the_reference(self):
        route = self.leg(shape="direct", route_plan=self.binding(1))
        self.assertEqual([n["id"] for n in route["nodes"]], ["inline"])
        self.assertEqual(route["route_plan"]["index"], 1)
        R.verify_route(json.loads(json.dumps(route)), R.ROOT)

    def test_a_route_without_a_plan_keeps_its_bytes(self):
        for shape, graph in (("direct", None), ("solo", None), ("staged", "execute,test"), ("staged", None)):
            with self.subTest(shape, graph=graph):
                one = self.leg(shape=shape, graph=graph)
                two = self.leg(shape=shape, graph=graph, route_plan=None)
                self.assertEqual(R.route_hash(one), R.route_hash(two))
                self.assertNotIn("route_plan", one)

    def test_a_continuation_inherits_the_plan_reference_and_verifies(self):
        source = self.leg(graph="execute,test,report", route_plan=self.binding(1))
        continuation = R.build_continuation_route(source, resume_from_node="execute", requested_boundary="execute",
                                                  reason="resume the planned leg", artifact_root=self.root)
        self.assertIsNone(continuation.get("requested_boundary_blocker"))
        self.assertEqual(continuation["route_plan"], source["route_plan"])
        verified = R.verify_route(json.loads(json.dumps(continuation)), R.ROOT)
        self.assertEqual(verified["route_plan"], RP.sealed_form(self.binding(1)))
        plain = self.leg(graph="execute,test,report")
        again = R.build_continuation_route(plain, resume_from_node="execute", requested_boundary="execute",
                                           reason="resume", artifact_root=self.root)
        self.assertNotIn("route_plan", again)                     # a route that never had a plan gains none

    def test_a_tampered_sealed_field_does_not_verify_and_a_missing_record_does(self):
        route = self.leg(shape="direct", route_plan=self.binding(1))
        forged = {**route, "route_plan": {**route["route_plan"], "index": 9}}
        forged["route_hash"] = R.route_hash(forged)
        forged["route_id"] = "rt-" + forged["route_hash"].split(":", 1)[1][:16]
        with self.assertRaisesRegex(ValueError, "route-plan-invalid:sealed"):
            R.verify_route(forged, R.ROOT)
        self.decision_path.unlink()
        R.verify_route(json.loads(json.dumps(route)), R.ROOT)       # a vanished record is not a route-hash error
        self.assertIsNone(RP.project_next_leg(route, "cyc_" + "a" * 32))

    def test_the_compose_cli_refuses_an_unreadable_plan_before_publication(self):
        common = [sys.executable, str(HERE / "capability-route.py"), "compose", "--shape", "direct", "--slug", "cli-leg",
                  "--capability", "autopilot-code", "--cwd", str(R.ROOT), "--artifact-root", str(self.root),
                  "--campaign-key", "framed-key", "--spec-read", "fixture", "--explain"]
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_DISPATCH_")}
        plain = subprocess.run(common, text=True, capture_output=True, env=env)
        bad = subprocess.run([*common, "--route-plan", f"{self.root}/nope.json#0"], text=True, capture_output=True, env=env)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertNotEqual(bad.returncode, 0, bad.stderr)
        self.assertEqual(bad.stdout, "")
        self.assertIn("compose-route-plan-refused", bad.stderr)
        self.assertNotIn("경로 계획을 읽지 못함", plain.stderr)
        self.assertNotIn("[경로]", bad.stderr)

    def test_route_plan_compose_card_bounds_preview_and_keeps_the_full_current_leg(self):
        parallel = [f"slice {index:02d}" for index in range(16)]
        record = RP.read_record(self.decision_path)
        decision = record["decision"]
        for proposal in [decision["proposal"], *(row.get("proposal") for row in decision["proposals"]
                                                   if isinstance(row, dict) and isinstance(row.get("proposal"), dict))]:
            proposal["legs"][0]["parallel"] = parallel
            proposal["legs"][1]["parallel"] = ["later leg only"]
        self.decision_path.write_bytes(RP.render(RP.build_record(decision, record.get("first_leg"))))
        binding = self.binding(0)
        self.assertEqual(binding["leg"]["parallel"], parallel)

        common = [sys.executable, str(HERE / "capability-route.py"), "compose", "--shape", "direct", "--slug",
                  "cli-parallel", "--capability", "autopilot-code", "--cwd", str(R.ROOT), "--artifact-root",
                  str(self.root), "--campaign-key", "framed-key", "--spec-read", "fixture", "--explain",
                  "--route-plan", f"{self.decision_path}#0"]
        env = {key: value for key, value in os.environ.items() if not key.startswith("AGENT_DISPATCH_")}
        result = subprocess.run(common, text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        route = json.loads(result.stdout)
        self.assertEqual(route["route_plan"], RP.sealed_form(binding))
        card_line, = [line.strip() for line in result.stderr.splitlines()
                      if line.strip().startswith("승인된 분할:")]
        self.assertIn("slice 00 · slice 01 · slice 02", card_line)
        self.assertIn("외 13개(route·owner 지시문에 전부)", card_line)
        self.assertNotIn("slice 03", card_line)
        self.assertNotIn("later leg only", card_line)

        later = self.leg(graph="execute,test,report", route_plan=self.binding(1))
        later_card = R.compose_card(later)
        self.assertIn("승인된 분할: later leg only", later_card)
        self.assertNotIn("slice 00", later_card)

        for values in (parallel[:1], parallel[:3]):
            decision = RP.read_record(self.decision_path)["decision"]
            for proposal in [decision["proposal"], *(row.get("proposal") for row in decision["proposals"]
                                                       if isinstance(row, dict) and isinstance(row.get("proposal"), dict))]:
                proposal["legs"][0]["parallel"] = values
            current = RP.build_record(decision)
            self.decision_path.write_bytes(RP.render(current))
            card = R.compose_card(self.leg(shape="direct", route_plan=self.binding(0)))
            self.assertIn("승인된 분할: " + " · ".join(values), card)
            self.assertNotIn("외 ", card)

    def test_fleet_plan_is_the_legs_capability_order_and_not_sealed(self):
        ns = mock.Mock(plan=None, campaign_key="k", parent_cycle=None)
        plan, source = R._resolve_compose_plan(ns, self.binding(0))
        self.assertEqual((plan, source), (["code"], "explicit"))
        route = self.leg(shape="direct", route_plan=self.binding(0))
        self.assertNotIn("plan", route)


class NextLegTest(PlanFixture):
    def test_the_projection_names_the_next_leg_with_its_parent_cycle_and_campaign(self):
        route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        finished = "cyc_" + "b" * 32
        leg = RP.project_next_leg(route, finished)
        self.assertEqual(set(leg), {"index", "leg", "compose_command"})
        self.assertEqual((leg["index"], leg["leg"]["shape"]), (1, "staged"))
        argv = shlex.split(leg["compose_command"])
        self.assertEqual(argv[argv.index("--route-plan") + 1], f"{self.decision_path}#1")
        self.assertEqual(argv[argv.index("--parent-cycle") + 1], finished)
        self.assertEqual(argv[argv.index("--campaign-key") + 1], "framed-key")
        self.assertEqual(argv[argv.index("--graph") + 1], "execute,test,report")
        self.assertEqual(argv[argv.index("--shape") + 1], "staged")
        # Run as printed, the command seals and starts the leg.
        self.assertEqual(argv[argv.index("compose") + 1], "--start")
        self.assertTrue(Path(argv[argv.index("--prompt-file") + 1]).is_file())

    def test_a_leg_without_cwd_prints_the_previous_legs_worktree(self):
        route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        previous_cwd = self.root.parent / "prepared-worktree"
        leg = RP.project_next_leg({**route, "cwd": str(previous_cwd)}, "cyc_" + "b" * 32)
        argv = shlex.split(leg["compose_command"])
        self.assertEqual(argv[argv.index("--cwd") + 1], str(previous_cwd))

    def test_the_last_leg_an_unreadable_record_and_a_lost_prompt_have_no_key(self):
        route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        last = {**route, "route_plan": {**route["route_plan"], "index": 1}}
        self.assertIsNone(RP.project_next_leg(last, "cyc_" + "b" * 32))
        self.assertIsNone(RP.project_next_leg({**route, "route_plan": {**route["route_plan"], "digest": "sha256:" + "0" * 64}},
                                              "cyc_" + "b" * 32))
        self.assertIsNone(RP.project_next_leg({k: v for k, v in route.items() if k != "route_plan"}, "cyc_" + "b" * 32))
        self.assertIsNone(RP.project_next_leg(route, ""))
        prompt = Path(self.record_data["decision"]["first_leg_compose"]["context"]["prompt_file"])
        prompt.rename(prompt.with_suffix(".gone"))
        self.assertIsNone(RP.project_next_leg(route, "cyc_" + "b" * 32))


class SecondLegCommandTest(S.OwnCheckout, PlanFixture):
    # A direct second leg needs no readiness probe, so the real CLI compiles the printed command.
    # It is a source start: its child process prepares in the frame's own checkout.
    LEGS = [DIRECT, {"capability": "autopilot-code", "shape": "direct", "why": "second"}]

    def test_cli_research_leg_keeps_approved_purpose_over_explicit_argument(self):
        record = self.record()
        leg = record["decision"]["proposal"]["legs"][1]
        leg.update(capability="autopilot-research", mode="market", delivers="reference")
        record["digest"] = RP.decision_digest(record["decision"])
        self.decision_path.write_bytes(RP.render(record))
        command = [sys.executable, str(HERE / "capability-route.py"), "compose", "--shape", "direct",
                   "--slug", "research-purpose", "--capability", "autopilot-research", "--capability-mode", "market",
                   "--artifact-root", str(self.root), "--campaign-key", "framed-key", "--spec-read", "fixture",
                   "--route-plan", f"{self.decision_path}#1", "--delivers", "deliverable"]
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_DISPATCH_")}
        done = subprocess.run(command, cwd=self.root, text=True, capture_output=True, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        route = json.loads(Path(result["route_file"]).read_text())
        self.assertEqual(route["delivers"], "reference")
        self.assertIn("approved leg value kept: delivers=reference", done.stderr)

    def test_route_plan_cli_without_cwd_uses_the_legs_folder_relative_to_the_original_frame(self):
        record = self.record()
        context = record["decision"]["first_leg_compose"]["context"]
        target = self.root.parent
        record["decision"]["proposal"]["legs"][1]["cwd"] = os.path.relpath(target, context["cwd"])
        record["digest"] = RP.decision_digest(record["decision"])
        self.decision_path.write_bytes(RP.render(record))
        command = [sys.executable, str(HERE / "capability-route.py"), "compose", "--start", "--shape", "direct",
                   "--slug", "chosen-cwd", "--capability", "autopilot-code", "--artifact-root", str(self.root),
                   "--campaign-key", "framed-key", "--spec-read", "fixture", "--prompt-file", context["prompt_file"],
                   "--route-plan", f"{self.decision_path}#1"]
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_DISPATCH_")}
        done = subprocess.run(command, cwd=self.root, text=True, capture_output=True, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        receipt = json.loads(done.stdout)
        route = json.loads(Path(receipt["route_file"]).read_text(encoding="utf-8"))
        self.assertEqual(route["cwd"], str(target))
        self.assertEqual(route["route_plan"]["index"], 1)
        self.assertEqual(receipt["state"], "inline")

    def test_a164_7_the_printed_command_seals_the_next_route_with_index_plus_one_and_the_parent_cycle(self):
        route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        parent = self.record()["decision"]["frame_route"]["cycle_id"]
        leg = RP.project_next_leg(route, parent)
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_DISPATCH_")}
        done = subprocess.run(shlex.split(leg["compose_command"]), text=True, capture_output=True, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        receipt = json.loads(done.stdout)
        second = json.loads(Path(receipt["route_file"]).read_text(encoding="utf-8"))
        self.assertEqual(second["route_plan"], {**route["route_plan"], "index": 1})
        self.assertEqual((second["parent_cycle_id"], second["campaign_key"]), (parent, "framed-key"))
        self.assertEqual(second["selection"]["shape"], "direct")
        # Both legs run in the one worktree the first leg prepared from the frame's checkout.
        self.assertEqual(Path(route["cwd"]).parent, (self.primary.parent / "repo-wt").resolve())
        self.assertEqual(second["cwd"], route["cwd"])
        self.assertEqual(route["repository_paths"]["checkout_top"], route["cwd"])
        self.assertEqual(route["repository_paths"]["primary_top"], str(self.primary))
        # Every leg of the same decision carries the frozen task and the start's execution scope.
        self.assertEqual(second["work_request"]["text"], route["work_request"]["text"])
        self.assertEqual(route["entry_execution_scope"], "complete")
        self.assertEqual((second["entry_execution_scope"], second["entry_scope_contract_version"]), ("complete", 1))
        self.assertNotIn("next_leg", json.dumps(receipt))
        # The printed command also started the leg: a direct leg answers with its inline task.
        self.assertEqual((receipt["state"], receipt["required_action"]), ("inline", "execute-inline"))


class PinnedPlanFixture(S.PinnedStartBase):
    """A framed route composed with pins, its decision record and its first leg, from the real flow."""

    LEGS = [DIRECT, {"capability": "autopilot-code", "shape": "direct", "why": "second"},
            {"capability": "autopilot-code", "shape": "direct", "why": "third"}]

    def setUp(self):
        super().setUp()
        self.set_briefs(self.LEGS, self.LEGS)
        self.set_interview({"legs": self.LEGS})
        self.first = self.settle()
        self.decision_path = self.record_path()
        self.record_data = self.record()
        self.parent = self.record_data["decision"]["frame_route"]["cycle_id"]
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_DISPATCH_")}

    def leg_route(self):
        return json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))

    def printed(self, route, cycle="cyc_" + "b" * 32):
        return shlex.split(RP.project_next_leg(route, cycle)["compose_command"])

    def run_compose(self, argv):
        # The printed command also starts the leg; these fixtures name a placeholder parent
        # cycle, so they run only the compose part and check what it seals.
        argv = [token for token in argv if token != "--start"]
        done = subprocess.run(argv, text=True, capture_output=True, env=self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(Path(json.loads(done.stdout)["route_file"]).read_text(encoding="utf-8"))

    @staticmethod
    def pin_values(argv):
        return [argv[i + 1] for i, token in enumerate(argv) if token == "--pin"]


class SelectionPinContinuationTest(PinnedPlanFixture):
    """The user's compose-time pins survive into every continuation leg (defect 1)."""

    FRAME_PINS = {"owner=claude", "worker=claude:sonnet@high", "frame=claude"}

    def test_next_leg_command_reads_the_current_leg_pin_changes(self):
        import route_authority as AUTH
        leg = self.leg_route()
        AUTH.record_pin_change(leg, target="owner", pin={"harness": "codex", "model": None, "effort": None},
                               by={"harness": "claude", "session_id": "parent"},
                               source="fixture", tuples=[], candidates=[])
        self.assertEqual(set(self.pin_values(self.printed(leg))),
                         {"owner=codex", "worker=claude:sonnet@high", "frame=claude"})

    def test_review_pin_change_is_inherited_by_the_next_leg(self):
        import route_authority as AUTH
        leg = self.leg_route()
        AUTH.record_pin_change(leg, target="review", pin={"harness": "codex", "model": None, "effort": None},
                               by={"harness": "claude", "session_id": "parent"},
                               source="fixture", tuples=[], candidates=[])
        argv = self.printed(leg)
        self.assertIn("review=codex", self.pin_values(argv))
        successor = self.run_compose(argv)
        self.assertEqual(successor["selection_pins"]["review"]["harness"], "codex")
        self.assertEqual(successor["selection_pins"]["worker"]["harness"], "claude")

    def test_the_printed_command_carries_every_pin_the_leg_was_sealed_with(self):
        leg0 = self.leg_route()
        self.assertEqual(leg0["selection_pins"], self.route["selection_pins"])
        argv = self.printed(leg0)
        self.assertEqual(set(self.pin_values(argv)), self.FRAME_PINS)
        self.assertEqual(len(self.pin_values(argv)), 3)

    def test_the_printed_command_seals_the_same_pins_on_the_next_leg_and_names_the_owner(self):
        second = self.run_compose(self.printed(self.leg_route()))
        self.assertEqual(second["selection_pins"], self.route["selection_pins"])
        self.assertEqual(second["work_request"]["owner_harness"], "claude")
        self.assertEqual(second["route_plan"]["index"], 1)

    def test_a_command_without_pin_tokens_inherits_them_from_the_frame_the_plan_names(self):
        argv = self.printed(self.leg_route())
        bare = []
        skip = False
        for token in argv:
            if skip:
                skip = False
            elif token == "--pin":
                skip = True
            else:
                bare.append(token)
        self.assertEqual(self.pin_values(bare), [])
        second = self.run_compose(bare)
        self.assertEqual(second["selection_pins"], self.route["selection_pins"])
        self.assertEqual(second["work_request"]["owner_harness"], "claude")

    def test_a_pin_given_on_the_command_replaces_only_its_own_target(self):
        argv = [("worker=codex" if token == "worker=claude:sonnet@high" else token) for token in self.printed(self.leg_route())]
        second = self.run_compose(argv)
        pins = second["selection_pins"]
        self.assertEqual(pins["worker"], {"harness": "codex", "model": None, "effort": None})
        self.assertEqual(pins["owner"], self.route["selection_pins"]["owner"])
        self.assertEqual(pins["frame"], self.route["selection_pins"]["frame"])
        self.assertEqual(second["work_request"]["owner_harness"], "claude")

    def test_a_command_that_repeats_only_some_pins_still_gets_the_rest_from_the_frame(self):
        bare = shlex.split(" ".join(shlex.quote(t) for t in self.printed(self.leg_route())))
        kept = []
        index = 0
        while index < len(bare):
            if bare[index] == "--pin" and bare[index + 1] != "owner=claude":
                index += 2
                continue
            kept.append(bare[index])
            index += 1
        second = self.run_compose(kept)
        self.assertEqual(second["selection_pins"], self.route["selection_pins"])

    def test_an_owner_flag_that_contradicts_the_inherited_owner_replaces_it(self):
        argv = [t for t in self.printed(self.leg_route())]
        argv += ["--owner", "codex"]
        stripped, skip = [], False
        for token in argv:
            if skip:
                skip = False
            elif token == "--pin":
                skip = True
            else:
                stripped.append(token)
        second = self.run_compose(stripped)
        self.assertEqual(second["selection_pins"]["owner"]["harness"], "codex")
        self.assertEqual(second["selection_pins"]["worker"], self.route["selection_pins"]["worker"])

    def test_the_chain_keeps_the_pins_through_three_legs(self):
        second = self.run_compose(self.printed(self.leg_route()))
        third = self.run_compose(self.printed(second, "cyc_" + "c" * 32))
        self.assertEqual(third["selection_pins"], self.route["selection_pins"])
        self.assertEqual(third["route_plan"]["index"], 2)
        self.assertEqual(third["work_request"]["owner_harness"], "claude")
        self.assertIsNone(RP.project_next_leg(third, "cyc_" + "d" * 32))

    def test_a_leg_sealed_before_pins_were_inherited_projects_the_frames_pins_for_the_next_command(self):
        old = {k: v for k, v in self.leg_route().items() if k != "selection_pins"}
        self.assertEqual(set(self.pin_values(self.printed(old))), self.FRAME_PINS)

    def test_a_forged_or_changed_frame_route_contributes_no_pin(self):
        old = {k: v for k, v in self.leg_route().items() if k != "selection_pins"}
        frame_file = self.root / ".runtime" / "routes" / f"{self.route['route_id']}.json"
        frame = json.loads(frame_file.read_text(encoding="utf-8"))
        frame["selection_pins"]["worker"]["harness"] = "codex"
        frame_file.write_text(json.dumps(frame, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(self.pin_values(self.printed(old)), [])

    def test_the_pin_tokens_are_shell_safe_and_leave_out_what_the_pin_does_not_name(self):
        pins = {"owner": {"harness": "claude", "model": None, "effort": None},
                "worker": {"harness": "codex", "model": "gpt-5.1/x:y", "effort": "high"},
                "frame": {"harness": "claude", "model": "opus", "effort": None}}
        tokens = RP.pin_tokens(pins)
        self.assertEqual(tokens, ["owner=claude", "frame=claude:opus", "worker=codex:gpt-5.1/x:y@high"])
        self.assertEqual(R._parse_selection_pins(shlex.split(shlex.join(tokens))), pins)
        self.assertEqual(RP.pin_tokens(None), [])
        self.assertEqual(RP.pin_tokens({}), [])


class SelectionPinFilteredTopModelTest(PinnedPlanFixture):
    PINS = ["worker=claude:opus@high", "frame=claude:opus@high"]

    def setUp(self):
        patch = patch_split(R, "_main_session_only_models", return_value="opus")
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()

    def test_a_model_the_compose_filter_dropped_is_not_revived_by_the_next_leg(self):
        self.assertEqual(self.route["selection_pins"]["worker"], {"harness": "claude", "model": None, "effort": None})
        self.assertEqual(self.route["selection_pins"]["frame"]["model"], "opus")
        argv = self.printed(self.leg_route())
        self.assertEqual(set(self.pin_values(argv)), {"worker=claude", "frame=claude:opus@high"})
        second = self.run_compose(argv)
        self.assertEqual(second["selection_pins"], self.route["selection_pins"])


class UnpinnedContinuationTest(S.OwnCheckout, PlanFixture):
    LEGS = [DIRECT, {"capability": "autopilot-code", "shape": "direct", "why": "second"}]

    def test_a_route_with_no_pin_prints_none_and_seals_none(self):
        route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        self.assertNotIn("selection_pins", route)
        argv = shlex.split(RP.project_next_leg(route, self.record_data["decision"]["frame_route"]["cycle_id"])["compose_command"])
        self.assertNotIn("--pin", argv)
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_DISPATCH_")}
        done = subprocess.run(argv, text=True, capture_output=True, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        second = json.loads(Path(json.loads(done.stdout)["route_file"]).read_text(encoding="utf-8"))
        self.assertNotIn("selection_pins", second)


class PinnedFourReceiptSurfacesTest(PinnedPlanFixture):
    """Every place a finished leg reports its next leg prints the same command, pins included."""

    def test_start_resume_and_the_route_plan_reader_print_the_same_pinned_command(self):
        leg_path = self.leg_routes()[0]
        route = json.loads(leg_path.read_text(encoding="utf-8"))
        self.finish_leg(route, leg_path)
        read = RP.next_leg_for_route(route)
        self.assertIsNotNone(read)
        self.assertEqual(set(self.pin_values(shlex.split(read["compose_command"]))), SelectionPinContinuationTest.FRAME_PINS)
        # The resume starts that next leg itself (plan cursor), sealed with the same pins the command prints.
        resumed = S.W.start_work(route, leg_path, self.jobs)
        self.assertEqual((resumed["state"], resumed["plan_advanced"]["leg"]), ("inline", read["index"]), resumed)
        started = json.loads(Path(resumed["plan_advanced"]["route_file"]).read_text(encoding="utf-8"))
        self.assertEqual(set(RP.pin_tokens(started["selection_pins"])), SelectionPinContinuationTest.FRAME_PINS)

    def test_the_other_receipt_surfaces_read_through_the_same_projection(self):
        for name in ("capability-route.py", "dispatch_completion_join.py", "inline_finish.py", "work_start.py"):
            # capability-route.py is split into capability_route_*.py parts; read them all.
            parts = sorted(HERE.glob(name[:-3].replace("-", "_") + "_*.py")) if name == "capability-route.py" else []
            text = "\n".join(path.read_text(encoding="utf-8") for path in (HERE / name, *parts))
            self.assertRegex(text, r"next_leg_for_route\(", name)
            self.assertNotIn("compose_argv(", text, name)


class NonGitRoutePlanScopeTest(unittest.TestCase):
    def test_mutating_first_leg_is_refused_before_worktree_preparation(self):
        with tempfile.TemporaryDirectory(prefix="route-plan-non-git-") as temp:
            cwd = Path(temp).resolve()
            leg = {"shape": "solo"}
            selection = {"nodes": [{"write_scope": ["source/**"]}]}
            kwargs = {"cwd": str(cwd), "selection_pins": None, "owner": "claude"}
            with mock.patch.object(RP, "leg_arguments", return_value={}), \
                 mock.patch.object(RP, "leg_cwd", return_value=str(cwd)), \
                 mock.patch.object(R, "_leg_compose_kwargs", return_value=kwargs), \
                 mock.patch.object(R, "compose_route", return_value=selection), \
                 mock.patch.object(R, "prepare_isolated_worktree") as prepare:
                with self.assertRaisesRegex(ValueError, "git 저장소 아님: source-mutating worker route"):
                    R.compile_first_leg(
                        leg, frame_route={"cwd": str(cwd), "artifact_root": str(cwd / ".agent_reports")},
                        frame_cycle_id="cyc_fixture", context={"slug": "fixture", "cwd": str(cwd),
                                                               "owner": "claude"},
                        binding={}, work_request=None, readiness=lambda _cwd: {},
                    )
            prepare.assert_not_called()


if __name__ == "__main__":
    unittest.main()
