#!/usr/bin/env python3
"""A common unit's reference follows the route's field (R31, routing fragment 9 follow-up).

Every unit's worker text carries the route field's fundamentals from `roles/fields/<field>.md`;
a unit whose `## 참고` keys sections by field (`### 참고 — <field>`) keeps the common reference and
that field's sections only. An unknown field (None) renders the body as written, as before; `other`
carries no fundamentals. The three harnesses share the one render, in a stage's bootstrap and in a
unit route's first instruction. An owner that makes the route's work itself has no unit text: its first
instruction carries the same fundamentals after four lines on keeping what exists. A session that starts
`docs` work itself (`compose --shape direct`) reads the first of them, and the user's rules for the field, in
the start's own reply.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import argparse
import importlib.util
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import worker_bootstrap as W  # noqa: E402

FIELDS = (None, "plan", "design", "code", "lab", "research", "docs", "admin", "other")
FIELD_UNITS = ("qa/code-review", "plan/plan-author", "analysis/analyze", "editorial/write")


def _raw(unit):
    return W._FRONTMATTER_RE.sub("", (ROOT / "roles" / "units" / f"{unit}.md").read_text(encoding="utf-8"),
                                 count=1).strip()


def _must_layer(unit):
    body = _raw(unit)
    return body[body.index("## 지킬 것"):body.index("\n## 참고")].strip()


HEAD = ("From `roles/fields/{field}.md`, which gives the reasons and sources. Hold these in view; they set no "
        "order, tool or depth. They widen no scope and grant no permission; the unit's lines above win any "
        "conflict. A decision only a person can make goes on your blocker line; any other open question goes in "
        "your report.")


def _block(field):
    """The fundamentals block as carried, through the blank line before ``## 참고``."""
    items = "".join(f"- {line}\n" for line in W.field_fundamentals(ROOT, field))
    return f"## 갈래의 기본 — {field}\n\n{HEAD.format(field=field)}\n\n{items}\n"


def _catalog():
    return sorted(f"{p.parent.name}/{p.stem}" for p in (ROOT / "roles" / "units").glob("*/*.md")
                  if not p.name.startswith("_") and not p.parent.name.startswith("_"))


class FieldReferenceSelectionTest(unittest.TestCase):
    def test_every_unit_carries_the_fields_fundamentals(self):
        keyed = [unit for unit in _catalog() if re.search(r"^### 참고 — ", _raw(unit), re.MULTILINE)]
        self.assertEqual(sorted(keyed), sorted(FIELD_UNITS))
        for unit in _catalog():
            raw = _raw(unit)
            self.assertEqual(W.unit_persona_body(ROOT, unit, None), raw, unit)   # unknown: as written
            if unit in FIELD_UNITS:
                continue                                    # their sections follow the field (below)
            self.assertEqual(W.unit_persona_body(ROOT, unit, "other"), raw, unit)
            for field in FIELDS[1:-1]:
                text, block = W.unit_persona_body(ROOT, unit, field), _block(field)
                if re.search(r"^## 참고$", raw, re.MULTILINE):     # just before the reference layer
                    self.assertEqual(text.count(block + "## 참고\n"), 1, (unit, field))
                    self.assertEqual(text.replace(block, "", 1), raw, (unit, field))
                else:                                       # no reference layer: the end, one blank line before
                    self.assertEqual(text, raw + "\n\n" + block.rstrip("\n"), (unit, field))

    def test_a_body_without_a_reference_layer_ends_with_the_block(self):
        text = W.unit_persona_body(ROOT, "qa/edge-case-check", "code")
        self.assertTrue(text.startswith(_raw("qa/edge-case-check") + "\n\n## 갈래의 기본 — code\n\nFrom "))
        self.assertTrue(text.endswith("they can never block\n  the stage by themselves.\n\n" + _block("code").strip()))

    def test_the_block_head_grants_nothing_and_the_field_units_keep_their_place(self):
        for unit in FIELD_UNITS:
            for field in FIELDS[1:-1]:
                text = W.unit_persona_body(ROOT, unit, field)
                self.assertEqual(text.count(_block(field) + "## 참고\n"), 1, (unit, field))
                self.assertEqual(text.count("## 갈래의 기본"), 1, (unit, field))

    def test_the_field_gets_its_fundamentals_and_its_sections_only(self):
        text = W.unit_persona_body(ROOT, "qa/code-review", "code")
        self.assertIn("## 갈래의 기본 — code", text)
        for line in ("- A change that makes things better is approved.", "- Change in small pieces.",
                     "- Tests come with the change.", "- A review after an incident does not blame."):
            self.assertEqual(text.count(line), 1, line)
        self.assertNotIn("[1–4]", text)                     # source numbers stay on the page
        self.assertNotIn("even if it is not perfect", text)  # and so do the glosses
        self.assertIn("### 참고 — code", text)
        self.assertIn("PyTorch: missing `.detach()`", text)
        # Order: the must layer, the fundamentals, then the reference with the common part before the field's.
        self.assertLess(text.index("### Limits"), text.index("## 갈래의 기본 — code"))
        self.assertLess(text.index("## 갈래의 기본 — code"), text.index("## 참고"))
        self.assertLess(text.index("**Scope and cost**"), text.index("### 참고 — code"))

    def test_a_field_with_no_section_of_its_own_gets_the_common_reference_and_its_fundamentals(self):
        docs = W.unit_persona_body(ROOT, "qa/code-review", "docs")
        self.assertIn("## 갈래의 기본 — docs", docs)
        self.assertIn("- The reader comes first: the first page tells someone new to the work what it is", docs)
        self.assertNotIn("### 참고 — code", docs)
        self.assertNotIn("PyTorch", docs)
        self.assertIn("**Scope and cost**", docs)
        lab = W.unit_persona_body(ROOT, "plan/plan-author", "lab")
        self.assertIn("- Set a baseline and change one thing at a time.", lab)
        self.assertNotIn("code-plan/code-refine stages", lab)
        self.assertIn("You are a technical planning specialist.", lab)
        self.assertIn("Dispatched as `autopilot-lab:eval-spec`", lab)    # the must line about lab stays
        code = W.unit_persona_body(ROOT, "plan/plan-author", "code")
        self.assertIn("This unit\nauthors the plan artifact inside the code-plan/code-refine stages", code)

    def test_an_unknown_field_renders_the_body_as_written(self):
        for unit in FIELD_UNITS:
            self.assertEqual(W.unit_persona_body(ROOT, unit, None), _raw(unit), unit)
        text = W.unit_persona_body(ROOT, "qa/code-review", None)
        self.assertNotIn("갈래의 기본", text)
        self.assertEqual(text.count("### 참고 — code, lab"), 1)       # one section for both fields, as written
        self.assertEqual(text.count("**Framework-specific pitfalls**"), 1)

    def test_other_or_a_field_with_no_section_carries_the_common_reference_only(self):
        common = W.unit_persona_body(ROOT, "qa/code-review", "other")
        self.assertNotIn("갈래의 기본", common)
        self.assertNotIn("### 참고 — ", common)
        self.assertIn("**Project convention adherence**", common)
        for field in ("nope", "Bad Value", 3):
            self.assertEqual(W.unit_persona_body(ROOT, "qa/code-review", field), common, field)

    def test_a_missing_page_drops_only_the_fundamentals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "roles" / "units" / "qa").mkdir(parents=True)
            shutil.copy(ROOT / "roles" / "units" / "qa" / "code-review.md", root / "roles" / "units" / "qa")
            # no roles/fields at all: the code section stays, no fundamentals, nothing raised
            no_page = W.unit_persona_body(root, "qa/code-review", "code")
            self.assertIn("### 참고 — code", no_page)
            self.assertNotIn("갈래의 기본", no_page)
            (root / "roles" / "fields").mkdir()
            (root / "roles" / "fields" / "code.md").write_text("# code\n\n## Not decided here\n\n- x\n",
                                                                encoding="utf-8")
            no_fundamentals = W.unit_persona_body(root, "qa/code-review", "code")
            self.assertNotIn("갈래의 기본", no_fundamentals)
            self.assertIn("### 참고 — code", no_fundamentals)

    def test_a_lab_review_keeps_the_five_code_criteria_once(self):
        lab = W.unit_persona_body(ROOT, "qa/code-review", "lab")
        self.assertIn("### 참고 — code, lab", lab)
        for name in ("Bug potential", "Performance", "Code quality", "Maintainability", "Framework-specific pitfalls"):
            self.assertEqual(lab.count(f"**{name}**"), 1, name)
        self.assertEqual(W.unit_persona_body(ROOT, "qa/code-review", "code").count("**Framework-specific pitfalls**"), 1)

    def test_a_dispatch_line_stays_common_for_plan_author(self):
        for field in ("code", "lab", "docs", "other"):
            text = W.unit_persona_body(ROOT, "plan/plan-author", field)
            self.assertIn("It is dispatched, never user-invoked directly.", text, field)
        self.assertNotIn("code-plan/code-refine stages", W.unit_persona_body(ROOT, "plan/plan-author", "lab"))

    def test_a_wrapped_fundamental_is_joined_before_it_is_cut(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "roles" / "fields").mkdir(parents=True)
            (root / "roles" / "fields" / "code.md").write_text(
                "# code\n\n## Fundamentals\n\n- A change that makes things\n  better is approved. — gloss\n  more gloss [1–4]\n"
                "- Second one [2]\n- Third — gloss [3]\n\n## Sources\n\n  1. not an item\n", encoding="utf-8")
            self.assertEqual(W.field_fundamentals(root, "code"),
                             ["A change that makes things better is approved.", "Second one", "Third"])

    def test_a_section_may_name_several_fields_and_is_carried_once(self):
        body = ("## 지킬 것\n\nmust\n\n## 참고\n\ncommon\n\n### 참고 — code, lab\n\nshared\n\n"
                "### 참고 — docs\n\ndocs only\n\n### Style\n\ncommon again\n")
        for field, shared, docs in (("code", True, False), ("lab", True, False), ("docs", False, True),
                                    ("design", False, False)):
            text = W.unit_field_reference(ROOT, body, field)
            self.assertEqual(("shared" in text, "docs only" in text), (shared, docs), field)
            self.assertIn("common again", text)
        self.assertEqual(W.unit_field_reference(ROOT, body, None), body)

    def test_a_tilde_fence_hides_a_section_heading(self):
        body = "## 지킬 것\n\nmust\n\n## 참고\n\ncommon\n\n~~~\n### 참고 — code\nfenced\n~~~\n\n### 참고 — docs\n\ndocs only\n"
        text = W.unit_field_reference(ROOT, body, "lab")
        self.assertIn("fenced", text)
        self.assertNotIn("docs only", text)

    def test_every_must_line_and_the_stance_stay_for_every_field(self):
        stance = W.unit_stance_text(ROOT, "qa/code-review")
        for unit in FIELD_UNITS:
            must = _must_layer(unit)
            for field in FIELDS:
                text = W.unit_persona_body(ROOT, unit, field)
                self.assertIn(must, text, (unit, field))
                self.assertEqual(text.count("## 지킬 것"), 1)
                self.assertEqual(text.count("## 참고\n"), 1)
                lines = [line for line in text.splitlines() if line.strip().startswith("- ")]
                self.assertEqual(len(lines), len(set(lines)), (unit, field))   # no line carried twice
        for field in FIELDS:
            boot = W.render_worker_bootstrap(ROOT, "review", unit="qa/code-review", field=field)
            self.assertEqual(boot.count(stance), 1)
            self.assertIn("Review stance: the shared stance text carried just above this body.",
                          boot[boot.index("## 지킬 것"):boot.index("## 참고\n")])
            self.assertIn(W.worker_terminal_contract(ROOT).splitlines()[0], boot)

    def test_a_section_heading_inside_a_fence_is_text(self):
        body = ("## 지킬 것\n\nmust\n\n## 참고\n\ncommon\n\n```\n### 참고 — code\nfenced\n```\n\n"
                "### 참고 — docs\n\ndocs only\n")
        self.assertIn("fenced", W.unit_field_reference(ROOT, body, "lab"))
        self.assertNotIn("docs only", W.unit_field_reference(ROOT, body, "lab"))
        fenced_only = "## 지킬 것\n\nmust\n\n## 참고\n\n```\n### 참고 — code\n```\n"
        self.assertEqual(W.unit_field_reference(ROOT, fenced_only, None), fenced_only)
        lab = W.unit_field_reference(ROOT, fenced_only, "lab")   # the fenced heading stays, as text
        self.assertEqual(lab, fenced_only.replace("\n## 참고\n", "\n" + _block("lab") + "## 참고\n").strip())


class AnalysisUnitTest(unittest.TestCase):
    """Routing fragment 11: the analysis unit has one must layer and a reference line per field."""

    UNIT = "analysis/analyze"
    LINES = {"code": "look at the contributing factors, not at a person",
             "lab": "Split the sources of variation before reading a difference",
             "design": "rate each problem's severity",
             "docs": "The reader, the structure, and each claim with its evidence",
             "research": "Keep the evidence apart from the assumptions",
             "admin": "Read the requirements one by one"}

    def test_the_head_is_a_read_only_stage_with_no_default_field(self):
        head = (ROOT / "roles" / "units" / "analysis" / "analyze.md").read_text(encoding="utf-8").split("---")[1]
        for line in ("unit: analysis/analyze", "family: analysis", "worker_type: stage", "floor: high",
                     "read_only: true", "stance: none"):
            self.assertIn(f"\n{line}\n", head)
        self.assertNotIn("\nfield:", head)   # a common unit: the route's field picks the reference

    def test_each_field_carries_its_own_line_and_the_whole_must_layer(self):
        must = _must_layer(self.UNIT)
        for line in ("Do not change the target.", "Do not bring in new outside material",
                     "name it as work for a research stage", "No conclusion without evidence."):
            self.assertIn(line, must)
        for field in FIELDS:
            text = W.unit_persona_body(ROOT, self.UNIT, field)
            self.assertIn(must, text, field)
            for other, line in self.LINES.items():
                self.assertEqual(line in text, field in (None, other), (field, other))
            self.assertEqual("## 갈래의 기본" in text, field not in (None, "other"), field)
        lab = W.unit_persona_body(ROOT, self.UNIT, "lab")
        self.assertIn("follow the result diagnosis in `qa/ml-debug`", lab)
        self.assertIn("`autopilot-lab:diagnose` is the review that judges it", lab)
        self.assertIn("## 갈래의 기본 — lab", lab)
        self.assertEqual(W.unit_persona_body(ROOT, self.UNIT, None), _raw(self.UNIT))

    def test_the_rendered_text_stays_small(self):
        sizes = {field: len(W.unit_persona_body(ROOT, self.UNIT, field).encode("utf-8")) for field in FIELDS}
        self.assertLess(max(sizes.values()), 4500, sizes)
        self.assertLess(sizes["other"], sizes[None])   # one field's line, not six


class WriteUnitTest(unittest.TestCase):
    """Routing fragment 11, writing half: one must layer, and reference lines for docs and admin."""

    UNIT = "editorial/write"
    LINES = {"docs": "One point per paragraph; keep each claim next to the evidence it rests on.",
             "admin": "Answer the form's requirements one by one"}

    def test_the_head_is_a_writing_stage_with_no_default_field(self):
        head = (ROOT / "roles" / "units" / "editorial" / "write.md").read_text(encoding="utf-8").split("---")[1]
        for line in ("unit: editorial/write", "family: editorial", "role: deep editor", "worker_type: stage",
                     "read_only: false", "stance: none", "  verdict: [done, blocked]"):
            self.assertIn(f"\n{line}\n", head)
        self.assertNotIn("\nfield:", head)      # docs and admin both use it: the route's field picks
        self.assertNotIn("\nbootstrap:", head)  # the work-style slot is fragment 12's, not made here

    def test_the_must_layer_keeps_every_line_the_design_names(self):
        must = _must_layer(self.UNIT)
        for line in ("**Input.** The settled outline and the evidence it rests on",
                     "the receiving side's form and\n  deadline", "also the apply list",
                     "**Output.** The draft, or the revised text,", "Outside the body",
                     "a list of the places written or changed",
                     "**Change nothing outside the settled outline and the apply list.**",
                     "**Invent no fact the evidence does not hold**",
                     "**A form keeps the receiving side's layout, fields, limits and deadline exactly as given.**",
                     "**Submitting and sending are the person's.**",
                     "Write nothing into mail, messengers or any\n  other outside communication tool",
                     "submit\n  nothing through a portal or service"):
            self.assertIn(line, must)
        # An entry the brief skips is listed, not a stop: the apply stage skips unmatched and STRUCT mutations.
        self.assertIn("listed, never guessed): end `verdict: PASS`", must)
        self.assertIn("`blocked`\n  when there is nothing to write from", must)
        self.assertIn("or a precondition the contract names stops the work", must)

    def test_each_field_carries_its_own_lines_and_the_whole_must_layer(self):
        must = _must_layer(self.UNIT)
        for field in FIELDS:
            text = W.unit_persona_body(ROOT, self.UNIT, field)
            self.assertIn(must, text, field)
            self.assertIn("This unit drafts and applies.", text)   # the boundary with polish, review, report
            for other, line in self.LINES.items():
                self.assertEqual(line in text, field in (None, other), (field, other))
        self.assertIn("## 갈래의 기본 — admin", W.unit_persona_body(ROOT, self.UNIT, "admin"))
        self.assertEqual(W.unit_persona_body(ROOT, self.UNIT, None), _raw(self.UNIT))

    def test_the_common_guidance_receives_writing_preferences(self):
        for field in ("docs", "admin"):
            with self.subTest(field=field):
                text = W.unit_persona_body(ROOT, self.UNIT, field)
                self.assertIn("mem bootstrap-context", text)
                self.assertIn("writing style", text)
                self.assertIn("analysis structure", text)
                self.assertIn("wording prevail", text)   # the outline and apply list come before delivered preferences

    def test_the_units_own_text_stays_small(self):
        # The unit's own text is its body as written, every field's section included. A field's render
        # keeps fewer sections and adds `roles/fields/<field>.md`'s fundamentals (plan's run to 1 KB);
        # that page owns them, so they are not weighed against this unit.
        own = len(_raw(self.UNIT).encode("utf-8"))
        self.assertLess(own, 4000, own)


class RouteFieldTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def route(self, value, name="route.json"):
        path = self.tmp / name
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return str(path)

    def field(self, route_file, unit="qa/code-review", binding=False):
        args = argparse.Namespace(unit=unit, route_file=None if binding else route_file,
                                  owner_route_binding=argparse.Namespace(route_file=route_file) if binding else None)
        return W.unit_route_field(args)

    def test_the_sealed_field_and_an_old_routes_recipe_field(self):
        self.assertEqual(self.field(self.route({"field": "docs", "capability": "autopilot-code"})), "docs")
        self.assertEqual(self.field(self.route({"field": "lab"}), binding=True), "lab")
        # sealed before fields existed: the recipe's default field, read only
        old = {"capability": "autopilot-apply", "capability_mode": "default"}
        path = self.route(old)
        self.assertEqual(self.field(path), "docs")
        self.assertEqual(json.loads(Path(path).read_text(encoding="utf-8")), old)
        self.assertEqual(self.field(self.route({"capability": "autopilot-code", "capability_mode": "dev"})), "code")

    def test_unknown_is_none_and_never_raises(self):
        for value in ({"field": None, "capability": "autopilot-code", "capability_mode": "dev"},
                      {"capability": "unit"}, {"capability": "route-frame"}, {"field": "Bad Value"},
                      {"capability": "no-such-kind"}, "{not json", "[1, 2]"):
            self.assertIsNone(self.field(self.route(value)), value)
        self.assertIsNone(self.field(str(self.tmp / "missing.json")))
        self.assertIsNone(self.field(None))
        self.assertIsNone(self.field(self.route({"field": "docs"}), unit=None))   # an owner has no unit text


def _adapter(harness):
    spec = importlib.util.spec_from_file_location(
        f"{harness}_dispatch_headless_field", ROOT / "adapters" / harness / "bin" / "dispatch-headless.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


KEEP_EXISTING = """\
- Keep what works. Behavior, screens and output that work today stay as they are unless the task says to change them. A case that worked and now comes late, or not at all, is not a limit to report: handle it in this change, or say the change is not finished.
- Before building something new, find what already does it and extend that. In an existing screen, deck, figure or \
document, the file's own piece in the same role wins over saved preferences, general defaults and words like "large"; \
only a size or style the person sets outright beats it. Copy that piece, change only the content, and compare old and \
new side by side at one scale before handing over.
- Report each behavior, look or value you removed or changed, and why, under `Removed or changed`; nothing disappears \
silently.
- A choice the person has not made keeps its current value; a new option goes behind a switch, never in as the default.
"""


class MakerOwnerTextTest(unittest.TestCase):
    """The owner that makes a route's work itself gets the keep-what-exists lines and its field's fundamentals."""

    ONE_SHOT = {"id": "one-shot", "kind": "capability-owner", "unit": "_kernel/owner", "dispatch_depth": 1,
                "terminal": True, "depends_on": [], "outputs": []}
    REVIEW = {"id": "impl-review", "kind": "review-worker", "unit": "qa/code-review", "dispatch_depth": 2,
              "depends_on": ["one-shot"], "outputs": ["review.md"]}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def route(self, *nodes, **extra):
        return {"route_id": "rt-maker", "route_hash": "sha256:" + "a" * 64, "capability": "autopilot-code",
                "capability_mode": "dev", "cwd": str(self.tmp), "artifact_root": str(self.tmp / "reports"),
                "effective_intensity": "quick", "human_gates": [], "human_gate_bindings": [],
                "nodes": list(nodes or (self.ONE_SHOT,)), **extra}

    def owner(self, route, *, bound=True):
        path = self.tmp / "route.json"
        path.write_text(json.dumps(route), encoding="utf-8")
        return argparse.Namespace(worker_type="owner", route_node=None, route_file=None if bound else str(path),
                                  owner_route_binding=argparse.Namespace(route_file=str(path)) if bound else None)

    def text(self, route, **kw):
        return W.owner_route_steps_prompt(self.owner(route, **kw), {})

    @staticmethod
    def fundamentals(field):
        return (f"Fundamentals of this route's field, {field} (reasons and sources: `roles/fields/{field}.md`):\n"
                + "".join(f"- {line}\n" for line in W.field_fundamentals(ROOT, field)))

    def test_a_solo_owner_gets_the_four_lines_and_its_fields_fundamentals(self):
        for field in ("plan", "design", "code", "lab", "research", "docs", "admin"):
            for bound in (True, False):
                with self.subTest(field=field, bound=bound):
                    text = self.text(self.route(field=field), bound=bound)
                    self.assertTrue(text.endswith(KEEP_EXISTING + self.fundamentals(field) + "\n"), text)
                    self.assertEqual(text.count("Keep what works."), 1)
        code = self.text(self.route(field="code"))
        for line in ("A change that makes things better is approved.", "Change in small pieces.",
                     "Tests come with the change.", "A review after an incident does not blame."):
            self.assertIn(f"\n- {line}\n", code)

    def test_no_field_leaves_the_four_lines_alone(self):
        for extra in ({"field": None}, {"field": "other"}, {"field": "Bad Value"}, {"field": "no-such-page"},
                      {"capability": "no-such-kind"}):
            with self.subTest(extra):
                text = self.text(self.route(**extra))
                self.assertTrue(text.endswith(KEEP_EXISTING + "\n"), text)
                self.assertNotIn("Fundamentals of this route's field", text)
        # sealed before fields existed: the recipe's default field, as a unit reads it
        self.assertIn(self.fundamentals("code"), self.text(self.route()))

    def test_every_solo_owner_gets_them_whatever_else_its_steps_say(self):
        with_transaction = dict(self.ONE_SHOT, write_scope=["source-scoped", "spec/**"])
        for name, route in (("nothing else to say", self.route(field="design", capability="autopilot-design")),
                            ("a spec transaction", self.route(with_transaction, field="design")),
                            ("a review it starts", self.route(self.ONE_SHOT, self.REVIEW, field="design")),
                            ("both", self.route(with_transaction, self.REVIEW, field="design"))):
            with self.subTest(name):
                text = self.text(route)
                self.assertEqual(text.count(KEEP_EXISTING + self.fundamentals("design")), 1, text)
                self.assertEqual("spec-transaction.py run" in text, name in ("a spec transaction", "both"), text)
                self.assertEqual("stage-dispatch-fallback.py" in text, name in ("a review it starts", "both"), text)

    def test_the_owner_of_a_team_route_and_a_stage_worker_get_neither(self):
        stage = {"id": "execute", "kind": "pipeline-stage", "unit": "dev/refactor", "dispatch_depth": 2,
                 "depends_on": [], "outputs": ["dev_logs/**"]}
        team = self.text(self.route(stage, field="code"))
        self.assertIn("Route steps (sealed route", team)
        for text in (team, W.owner_route_steps_prompt(
                argparse.Namespace(**{**vars(self.owner(self.route(field="code"))), "worker_type": "stage"}), {})):
            self.assertNotIn("Keep what works.", text)
            self.assertNotIn("Fundamentals of this route's field", text)

    def test_the_added_text_stays_short(self):
        for field in ("plan", "design", "code", "lab", "research", "docs", "admin", None):
            with self.subTest(field):
                text = W.maker_owner_prompt(self.route(field=field))
                self.assertLessEqual(len(text.strip().splitlines()), 14, text)
                self.assertLess(len(text.encode("utf-8")), 2600, text)

    def test_the_first_instruction_is_one_text_across_the_harnesses(self):
        adapters = {harness: _adapter(harness)._ADAPTER for harness in ("claude", "codex", "opencode")}
        for field in ("code", "design", None):
            args = self.owner(self.route(field=field))
            texts = {harness: h.assignment_prompt(args, "Fix it.", {}) for harness, h in adapters.items()}
            self.assertEqual(len(set(texts.values())), 1, field)
            self.assertTrue(texts["claude"].startswith("Assignment:\nFix it."))
            self.assertEqual(texts["claude"].count(KEEP_EXISTING + (self.fundamentals(field) if field else "")), 1)


class ExistingFileTest(unittest.TestCase):
    """What is added to an existing file keeps that file's own values, whoever makes it: the owner that makes the work itself
    (KEEP_EXISTING, above) and the design maker of a team route. The verifier looks at the two side by side."""

    def test_the_maker_and_the_verifier_carry_it_once(self):
        maker = " ".join(_must_layer("design/maker").split())
        for line in ("the file's own piece in the same role wins** over saved preferences, general defaults and words like \"large\"; "
                     "only a size or style the person sets outright beats it.", "Copy that piece and change only the content.",
                     "compare old and new side by side at one scale and report each size, line, type or symbol that differs, and why.",
                     "Finish an architecture figure as shapes the person can edit."):
            self.assertEqual(maker.count(line), 1, line)
        self.assertEqual(_must_layer("design/verifier").count("seen side by side at one scale"), 1)

    def test_the_owner_that_makes_the_work_carries_it(self):
        text = W.maker_owner_prompt({"nodes": [MakerOwnerTextTest.ONE_SHOT], "field": "design"})
        for line in ("the file's own piece in the same role wins over saved preferences, general defaults and words like \"large\"",
                     "only a size or style the person sets outright beats it", "compare old and new side by side at one scale before handing over",
                     "Report each behavior, look or value you removed or changed, and why"):
            self.assertEqual(text.count(line), 1, line)


class ThreeHarnessRenderTest(unittest.TestCase):
    """Claude, Codex and OpenCode build the same unit text from the route's field."""

    HARNESSES = ("claude", "codex", "opencode")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.adapters = {harness: _adapter(harness) for harness in self.HARNESSES}

    def route(self, route):
        path = self.tmp / f"route-{len(list(self.tmp.glob('route-*.json')))}.json"
        path.write_text(json.dumps(route), encoding="utf-8")
        return str(path)

    def stage_args(self, route_file, unit="qa/code-review", worker_type="review"):
        return argparse.Namespace(worker_type=worker_type, dispatch_depth=2, worker_role=None, route_node="impl-review",
                                  capability="autopilot-code", completion_gate=None, assigned_contract="code-review",
                                  unit=unit, route_file=route_file, owner_route_binding=None)

    def stage_text(self, harness, args):
        adapter = self.adapters[harness]
        return adapter.DISPATCH_MAIN.bind_worker_contract(adapter._ADAPTER, args, profile_type=None)

    def test_a_stage_bootstrap_is_one_render_across_the_harnesses(self):
        for route, field in (({"field": "docs"}, "docs"), ({"field": "code"}, "code"),
                             ({"capability": "autopilot-apply", "capability_mode": "default"}, "docs"),   # old route
                             ({"field": None}, None), ({"capability": "unit"}, None)):
            path = self.route(route)
            texts = {harness: self.stage_text(harness, self.stage_args(path)) for harness in self.HARNESSES}
            self.assertEqual(len(set(texts.values())), 1, route)
            self.assertEqual(texts["claude"], W.render_worker_bootstrap(ROOT, "review", unit="qa/code-review",
                                                                        field=field))
            if field is None:                      # an unknown field is the unit text as written
                self.assertIn("### 참고 — code, lab", texts["claude"])
                self.assertNotIn("갈래의 기본", texts["claude"])
        docs = self.stage_text("codex", self.stage_args(self.route({"field": "docs"})))
        self.assertIn("## 갈래의 기본 — docs", docs)
        self.assertNotIn("PyTorch", docs)

    def test_the_analysis_stage_is_one_render_across_the_harnesses(self):
        for field in ("code", "lab", "docs", None):
            path = self.route({"field": field})
            args = self.stage_args(path, unit="analysis/analyze", worker_type="stage")
            texts = {harness: self.stage_text(harness, args) for harness in self.HARNESSES}
            self.assertEqual(len(set(texts.values())), 1, field)
            self.assertEqual(texts["claude"], W.render_worker_bootstrap(ROOT, "stage", unit="analysis/analyze",
                                                                        field=field))
            self.assertIn(_must_layer("analysis/analyze"), texts["claude"])
            self.assertEqual("### 참고 — code" in texts["claude"], field in ("code", None), field)

    def test_the_write_stage_is_one_render_across_the_harnesses(self):
        # The draft and apply nodes are docs routes; an old route reads its recipe's field.
        for route, field in (({"field": "docs"}, "docs"), ({"field": "admin"}, "admin"),
                             ({"capability": "autopilot-draft", "capability_mode": "doc"}, "docs"),
                             ({"capability": "autopilot-apply", "capability_mode": "default"}, "docs")):
            path = self.route(route)
            args = self.stage_args(path, unit="editorial/write", worker_type="stage")
            texts = {harness: self.stage_text(harness, args) for harness in self.HARNESSES}
            self.assertEqual(len(set(texts.values())), 1, route)
            self.assertEqual(texts["claude"], W.render_worker_bootstrap(ROOT, "stage", unit="editorial/write",
                                                                        field=field))
            self.assertIn("**Submitting and sending are the person's.**", texts["claude"])
            self.assertEqual("### 참고 — admin" in texts["claude"], field == "admin", route)

    def test_an_unreadable_route_still_renders_the_unit_text_as_written(self):
        for path in (str(self.tmp / "missing.json"), self.route({"field": "docs"}).replace("route-", "gone-")):
            text = self.stage_text("opencode", self.stage_args(path))
            self.assertEqual(text, W.render_worker_bootstrap(ROOT, "review", unit="qa/code-review"))
            self.assertIn("Portable Worker Kernel", text)

    def test_a_unit_without_field_sections_gets_the_routes_fundamentals(self):
        path, block = self.route({"field": "code"}), _block("code")
        for unit, worker_type in (("dev/backend", "stage"), ("qa/test", "review"), ("editorial/report", "stage")):
            args = self.stage_args(path, unit=unit, worker_type=worker_type)
            texts = {harness: self.stage_text(harness, args) for harness in self.HARNESSES}
            self.assertEqual(len(set(texts.values())), 1, unit)
            self.assertEqual(texts["claude"].count(block + "## 참고\n"), 1, unit)   # just before the reference
            self.assertEqual(texts["claude"].replace(block, "", 1),
                             W.render_worker_bootstrap(ROOT, worker_type, unit=unit), unit)

    def unit_leg(self, harness, field_route, unit="plan/plan-author", worker_type="stage"):
        adapter = self.adapters[harness]
        args = argparse.Namespace(
            capability="unit", capability_mode="default", worker_mode=unit, qa="quick", intensity="quick",
            dispatch_depth=1, worker_type=worker_type, attempt_id="att-field", assigned_contract="unit",
            route_node="unit", route_file=self.route(field_route), route_id="rt-field", owner_route_binding=None,
            unit=unit, worktree=str(self.tmp), artifact_root=str(self.tmp), parent_attempt_id=None,
            continues_attempt_id=None, completion_gate=None)
        with mock.patch.object(W, "resolve_node_scope", return_value={}), \
                mock.patch.object(W, "_child_scope_environment", return_value={}), \
                mock.patch.object(W, "node_scope_prompt", return_value="Node scope: fixed.\n"), \
                mock.patch.object(W, "_bootstrap_memory_block", return_value="WS-ONE keep plans short."), \
                mock.patch.object(adapter.DISPATCH_MAIN, "dispatch_metadata_prompt",
                                  return_value="Dispatch metadata:\n- unit: x\n"):
            return adapter.DISPATCH_MAIN.unit_leg_prompt(adapter._ADAPTER, args, "Write the eval spec.\n")

    def test_a_unit_routes_first_instruction_carries_the_same_unit_text(self):
        for field in ("lab", "code", None):
            prompts = {harness: self.unit_leg(harness, {"capability": "unit", "field": field})
                       for harness in self.HARNESSES}
            self.assertEqual(len(set(prompts.values())), 1, field)
            prompt = prompts["claude"]
            self.assertTrue(prompt.startswith(W.unit_persona_body(ROOT, "plan/plan-author", field)), field)
            self.assertEqual(prompt.count("WS-ONE keep plans short."), 1)     # the work style, once
            self.assertIn("after this turn's instruction and the project's conventions", prompt)
            self.assertLess(prompt.index("WS-ONE"), prompt.index("Assignment:\nWrite the eval spec."))
            self.assertIn("exactly these three newline-delimited", prompt)
        lab = self.unit_leg("codex", {"capability": "unit", "field": "lab"})
        self.assertIn("- Record every run.", lab)
        self.assertNotIn("code-plan/code-refine stages", lab)
        old = self.unit_leg("opencode", {"capability": "unit"})       # an old unit route, sealed without a field
        self.assertNotIn("갈래의 기본", old)
        self.assertIn("### 참고 — code", old)            # the body as written, as before the selection

    def review_leg(self, harness, field):
        adapter = self.adapters[harness]
        args = argparse.Namespace(
            capability="unit", capability_mode="default", worker_mode="qa/code-review", qa="quick", intensity="quick",
            dispatch_depth=1, worker_type="review", attempt_id="att-field", assigned_contract="unit",
            route_node="unit", route_file=self.route({"capability": "unit", "field": field}), route_id="rt-field",
            owner_route_binding=None, unit="qa/code-review", worktree=str(self.tmp), artifact_root=str(self.tmp),
            parent_attempt_id=None, continues_attempt_id=None, completion_gate=None)
        with mock.patch.object(W, "resolve_node_scope", return_value={}), \
                mock.patch.object(W, "_child_scope_environment", return_value={}), \
                mock.patch.object(W, "node_scope_prompt", return_value="Node scope: fixed.\n"), \
                mock.patch.object(W, "_bootstrap_memory_block", return_value="WS-ONE keep reviews short."), \
                mock.patch.object(adapter.DISPATCH_MAIN, "dispatch_metadata_prompt",
                                  return_value="Dispatch metadata:\n- unit: x\n"):
            return adapter.DISPATCH_MAIN.unit_leg_prompt(adapter._ADAPTER, args, "Review the diff.\n")

    def test_the_review_unit_a_unit_route_really_runs(self):
        # qa/code-review (a review worker, read-only) is the unit that runs as a unit route: stance first, once.
        stance = W.unit_stance_text(ROOT, "qa/code-review")
        for field in ("code", None):
            prompts = {harness: self.review_leg(harness, field) for harness in self.HARNESSES}
            self.assertEqual(len(set(prompts.values())), 1, field)
            prompt = prompts["claude"]
            self.assertTrue(prompt.startswith(stance), field)               # the stance leads the text
            self.assertEqual(prompt.count(stance), 1, field)                 # and is carried once
            self.assertIn(_must_layer("qa/code-review"), prompt)
            self.assertEqual(prompt.count("WS-ONE keep reviews short."), 1)
            self.assertIn("exactly these three newline-delimited", prompt)
            # Measured without the checkout's own path, which the prompt repeats and no limit is about.
            self.assertLess(len(prompt.replace(str(ROOT), "").encode("utf-8")), 15400)
        code = self.review_leg("claude", "code")
        self.assertIn("## 갈래의 기본 — code", code)
        self.assertIn("Hold these in view; they set no order, tool or depth.", code)
        for name in ("Bug potential", "Performance", "Code quality", "Maintainability", "Framework-specific pitfalls"):
            self.assertEqual(code.count(f"**{name}**"), 1, name)
        unknown = self.review_leg("claude", None)                           # unknown: the old text, as written
        self.assertNotIn("갈래의 기본", unknown)
        raw = W.unit_persona_body(ROOT, "qa/code-review", None)
        self.assertIn(raw, unknown)
        self.assertEqual(unknown.count("**Framework-specific pitfalls**"), 1)


def _decision_rule(*paths):
    return (f"The user's earlier decisions are recorded in {', '.join(f'`{p}`' for p in paths)}. Read the lines "
            "that cover what you touch. Where the task text you were given (work request, released task context, "
            "corrections or Assignment) differs from a decision there, keep the decision and name the mismatch in "
            "your report; where that text quotes the user's own newer words, follow those words. The same holds "
            "for the expected values of tests that guard a decision.\n\n")


class UserDecisionsTest(unittest.TestCase):
    """A Git-tracked `USER-DECISIONS.md` reaches the first instruction of every worker that plans, makes or
    code-reviews there, once; without one the instruction is byte for byte what it was."""

    HARNESSES = ("claude", "codex", "opencode")
    STAGE = {"id": "execute", "kind": "pipeline-stage", "unit": "dev/refactor", "dispatch_depth": 2,
             "depends_on": [], "outputs": ["dev_logs/**"]}

    @classmethod
    def setUpClass(cls):
        cls.adapters = {harness: _adapter(harness) for harness in cls.HARNESSES}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()

    def folder(self, name, *files, git=True, tracked=True):
        root = self.tmp / name
        root.mkdir()
        if git:
            subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
        for file in files:
            path = root / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("- D-1: keep the bar folded.\n", encoding="utf-8")
        if git and tracked and files:
            subprocess.run(["git", "-C", str(root), "add", "--", *files], check=True, capture_output=True)
        return root

    def route(self, *nodes):
        route = {"route_id": "rt-decisions", "route_hash": "sha256:" + "a" * 64, "capability": "autopilot-code",
                 "capability_mode": "dev", "field": "code", "artifact_root": str(self.tmp / "reports"),
                 "effective_intensity": "quick", "human_gates": [], "human_gate_bindings": [], "nodes": list(nodes)}
        path = self.tmp / f"route-{len(list(self.tmp.glob('route-*.json')))}.json"
        path.write_text(json.dumps(route), encoding="utf-8")
        return str(path)

    def one_text(self, build):
        """The first instruction, identical across the three harnesses."""
        texts = {harness: build(adapter) for harness, adapter in self.adapters.items()}
        self.assertEqual(len(set(texts.values())), 1)
        return texts["claude"]

    def maker(self, worktree):
        args = argparse.Namespace(worker_type="owner", route_node=None, route_file=None, worktree=str(worktree),
                                  owner_route_binding=argparse.Namespace(
                                      route_file=self.route(MakerOwnerTextTest.ONE_SHOT)))
        return self.one_text(lambda h: h.assignment_prompt(args, "Fix it.", {}))

    def stage(self, worktree, unit, worker_type="stage"):
        args = argparse.Namespace(worker_type=worker_type, route_node="execute", route_file=self.route(self.STAGE),
                                  owner_route_binding=None, worktree=str(worktree), unit=unit)
        with mock.patch.object(W, "resolve_node_scope", return_value=argparse.Namespace(output_dir=None)), \
                mock.patch.object(W, "_child_scope_environment", return_value={}), \
                mock.patch.object(W, "node_scope_prompt", return_value="Node scope: fixed.\n"):
            return self.one_text(lambda h: h.assignment_prompt(args, "Fix it.", {}))

    def unit_leg(self, worktree, unit="qa/code-review", worker_type="review"):
        args = argparse.Namespace(
            capability="unit", capability_mode="default", worker_mode=unit, qa="quick", intensity="quick",
            dispatch_depth=1, worker_type=worker_type, attempt_id="att-decisions", assigned_contract="unit",
            route_node="unit", route_file=self.route(), route_id="rt-decisions", owner_route_binding=None,
            unit=unit, worktree=str(worktree), artifact_root=str(self.tmp), parent_attempt_id=None,
            continues_attempt_id=None, completion_gate=None)

        def build(adapter):
            with mock.patch.object(W, "resolve_node_scope", return_value={}), \
                    mock.patch.object(W, "_child_scope_environment", return_value={}), \
                    mock.patch.object(W, "node_scope_prompt", return_value="Node scope: fixed.\n"), \
                    mock.patch.object(W, "_bootstrap_memory_block", return_value=""), \
                    mock.patch.object(adapter.DISPATCH_MAIN, "dispatch_metadata_prompt",
                                      return_value="Dispatch metadata:\n"):
                return adapter.DISPATCH_MAIN.unit_leg_prompt(adapter._ADAPTER, args, "Review the diff.\n")
        return self.one_text(build)

    def builds(self, worktree):
        return {"maker owner": self.maker(worktree),
                "plan stage": self.stage(worktree, "plan/plan-author"),
                "execute stage": self.stage(worktree, "dev/frontend"),
                "design build stage": self.stage(worktree, "design/maker"),
                "code review stage": self.stage(worktree, "qa/code-review", worker_type="review"),
                "code review unit route": self.unit_leg(worktree)}

    def without_paragraph(self, worktree):
        with mock.patch.object(W, "user_decisions_prompt", return_value=""):
            return self.builds(worktree)

    def test_a_tracked_file_reaches_each_first_instruction_once(self):
        root = self.folder("with", "app/USER-DECISIONS.md", "app/NOT-USER-DECISIONS.md")
        rule = _decision_rule(root / "app" / "USER-DECISIONS.md")
        plain = self.without_paragraph(root)
        for name, text in self.builds(root).items():
            with self.subTest(name):
                self.assertEqual(text.count(rule), 1, text)
                self.assertEqual(text.count("USER-DECISIONS.md"), 1, text)
                before = text.replace(rule, "", 1)
                if name == "maker owner":      # the header names the one thing that now holds over the Assignment
                    over = ", except over the user's earlier decisions, in the paragraph below this list"
                    self.assertIn(f"the Assignment wins any conflict{over}. ", before)
                    before = before.replace(over, "")
                self.assertEqual(before, plain[name])

    def test_the_rule_covers_a_stage_whose_task_stands_in_the_work_request(self):
        # A stage's Assignment is often only a general heading; its task is in the request block above it.
        import work_intent
        root = self.folder("staged", "USER-DECISIONS.md")
        route_file = self.route(self.STAGE)
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
        route["work_request"] = {"text": "Keep tap-to-open as it is now.\n"}
        Path(route_file).write_text(json.dumps(route), encoding="utf-8")
        args = argparse.Namespace(worker_type="stage", route_node="execute", route_file=route_file,
                                  route_id="rt-decisions", owner_route_binding=None, worktree=str(root),
                                  unit="dev/frontend", jobs=str(self.tmp / "no-jobs.log"), parent_attempt_id=None)
        with mock.patch.object(W, "resolve_node_scope", return_value=argparse.Namespace(output_dir=None)), \
                mock.patch.object(W, "_child_scope_environment", return_value={}), \
                mock.patch.object(W, "node_scope_prompt", return_value="Node scope: fixed.\n"):
            text = self.one_text(lambda h: W.released_task_prompt(args)
                                 + h.assignment_prompt(args, "Run the requested portable harness work.", {}))
        request, assignment = text.split("Assignment:\n", 1)
        self.assertIn("Keep tap-to-open as it is now.", request)
        self.assertNotIn("tap-to-open", assignment)
        self.assertTrue(work_intent.REQUEST_PREFIX.lower().startswith("work request"))
        self.assertIn("Where the task text you were given (work request, released task context, corrections or "
                      "Assignment) differs from a decision there, keep the decision", assignment)

    def test_a_file_in_a_merge_conflict_is_named_once(self):
        root = self.folder("conflict", "USER-DECISIONS.md")
        blob = subprocess.run(["git", "-C", str(root), "hash-object", "-w", "USER-DECISIONS.md"], check=True,
                              capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", str(root), "rm", "-q", "--cached", "USER-DECISIONS.md"], check=True)
        subprocess.run(["git", "-C", str(root), "update-index", "--index-info"], check=True, text=True,
                       input="".join(f"100644 {blob} {stage}\tUSER-DECISIONS.md\n" for stage in (1, 2, 3)))
        self.assertEqual(W.user_decisions_prompt(str(root)), _decision_rule(root / "USER-DECISIONS.md"))

    def test_every_tracked_file_is_named_wherever_it_lies(self):
        root = self.folder("many", "USER-DECISIONS.md", "app/my ui/USER-DECISIONS.md", "lib/USER-DECISIONS.md")
        rule = _decision_rule(*(root / name for name in
                                ("USER-DECISIONS.md", "app/my ui/USER-DECISIONS.md", "lib/USER-DECISIONS.md")))
        self.assertEqual(W.user_decisions_prompt(str(root)), rule)

    def test_no_file_or_no_git_leaves_every_instruction_as_it_was(self):
        for name, root in (("no file", self.folder("none", "README.md")),
                           ("untracked file", self.folder("untracked", "USER-DECISIONS.md", tracked=False)),
                           ("not a repository", self.folder("plain", "USER-DECISIONS.md", git=False))):
            with self.subTest(name), mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.tmp)}):
                self.assertEqual(self.builds(root), self.without_paragraph(root))
                for text in self.builds(root).values():
                    self.assertNotIn("USER-DECISIONS", text)
                self.assertIn("the Assignment wins any conflict. A decision only a person", self.maker(root))

    def test_a_failed_lookup_never_blocks_the_launch(self):
        root = self.folder("fail", "USER-DECISIONS.md")
        for failure in (subprocess.TimeoutExpired("git", 3), OSError("no git"), ValueError("bad")):
            with self.subTest(failure), mock.patch.object(W.subprocess, "run", side_effect=failure):
                self.assertEqual(W.user_decisions_prompt(str(root)), "")
        self.assertEqual(W.user_decisions_prompt(str(self.tmp / "missing")), "")
        self.assertEqual(W.user_decisions_prompt(None), "")

    def test_other_workers_do_not_get_it(self):
        root = self.folder("others", "USER-DECISIONS.md")
        for unit in ("qa/plan-review", "qa/test", "editorial/report", "general/explore"):
            with self.subTest(unit):
                self.assertNotIn("USER-DECISIONS", self.stage(root, unit))
        team = argparse.Namespace(worker_type="owner", route_node=None, route_file=self.route(self.STAGE),
                                  owner_route_binding=None, worktree=str(root), unit="_kernel/owner")
        self.assertNotIn("USER-DECISIONS", W.owner_route_steps_prompt(team, {}) + W.worker_decisions_prompt(team))


class DirectDocsStart(unittest.TestCase):
    """What `compose --start --shape direct` prints for `docs` work, and that no other field's reply moves."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="direct-docs-"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.env = {**os.environ, "HOME": str(cls.tmp / "home"), "XDG_STATE_HOME": str(cls.tmp / "state"),
                   "MEM_STORE": str(cls.tmp / "mem"), "MEM_EXCHANGE_AUTO": "0", "LANG": "ko_KR.UTF-8"}
        for name in ("home", "state", "mem"):
            (cls.tmp / name).mkdir(mode=0o700)
        for rule in ("보고서의 표에는 칸마다 단위를 적고, 단위가 다른 값은 한 칸에 섞지 않는다.",
                     "그림에는 무엇을 견주는지 알 수 있는 제목을 달고, 축 이름을 줄이지 않는다.",
                     "발표 자료의 마지막 장에는 정할 것을 하나만 적고 나머지는 앞 장으로 옮긴다."):
            subprocess.run([sys.executable, str(ROOT / "tools/memory/mem.py"), "add", "durable", "preference", rule,
                            "--scope", "global", "--headline", rule, "--topic", "field:docs"],
                           env=cls.env, cwd=cls.tmp, check=True, capture_output=True, timeout=60)

    def reply(self, field, **env):
        folder = Path(tempfile.mkdtemp(dir=self.tmp))
        (folder / "task.txt").write_text("Intent: 글 하나.\nDone: 파일 하나.\n", encoding="utf-8")
        done = subprocess.run([sys.executable, str(ROOT / "utilities/capability-route.py"), "compose", "--start", "--shape",
                               "direct", "--field", field, "--slug", "same", "--campaign-key", "same", "--prompt-file", "task.txt"],
                              env={**self.env, **env}, cwd=folder, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.splitlines()[0]), done.stderr

    def test_a_docs_start_carries_the_first_fundamental_and_two_rule_titles(self):
        receipt, card = self.reply("docs")
        lines = card.splitlines()[-4:-1]    # just above the `next:` line
        self.assertIn(W.field_fundamentals(ROOT, "docs")[0], lines[0], card)
        self.assertEqual([line.count("`mem show ") for line in lines], [0, 1, 1])
        self.assertEqual(card.count("`mem show "), 2)
        self.assertNotIn("pre_execution_answers", receipt)    # the lines take their place
        self.assertEqual(receipt["required_action"], "execute-inline")

    def test_an_unreadable_memory_leaves_only_its_titles_out(self):
        receipt, card = self.reply("docs", MEM_STORE=str(self.tmp / "none"))
        self.assertIn(W.field_fundamentals(ROOT, "docs")[0], card)
        self.assertNotIn("`mem show ", card)
        self.assertEqual(receipt["state"], "inline")

    def test_another_field_keeps_its_reply(self):
        for field in ("plan", "admin"):
            receipt, card = self.reply(field)
            self.assertNotIn("roles/fields/", card, field)
            self.assertNotIn("`mem show ", card, field)
            self.assertIn("pre_execution_answers", receipt, field)

    def test_only_rules_with_the_label_are_named_and_a_body_line_stands_for_a_missing_title(self):
        block = ("# Saved preferences\n## [durable/preference] a_1 (global) · matched: field:docs · direct\n  첫 줄이다.\n"
                 "# Also matching\n- [durable/preference] b_2 모두의 규칙 · matched: audience:all · direct\n"
                 "- [durable/preference] c_3 문서 규칙 · matched: field:docs\n- [durable/preference] d_4 넘친 것 · matched: field:docs\n")
        with mock.patch.object(W, "_read_memory", return_value=block):
            self.assertEqual(W.rule_titles("field:docs", self.tmp, 2), [("a_1", "첫 줄이다."), ("c_3", "문서 규칙")])
        with mock.patch.object(W, "_read_memory", return_value=""):
            self.assertEqual(W.rule_titles("field:docs", self.tmp, 2), [])


if __name__ == "__main__":
    unittest.main()
