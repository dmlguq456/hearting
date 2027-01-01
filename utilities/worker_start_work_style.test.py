#!/usr/bin/env python3
"""A worker's first prompt carries the user's work-style records for its unit and field (design 12c).

Real wrapper prompt assembly for all three harnesses, a real ``mem`` over a throwaway store. Each scene
is a worker prompt the wrapper builds; the fixture records are invented.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import re
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
MEM = ROOT / "tools" / "memory" / "mem.py"
HARNESSES = ("claude", "codex", "opencode")
SECTION = "Unit bootstrap material (runtime-supplied, read-only reference):"

RECORDS = (   # (body, topics, headline)
    ("WS-UNIT keep review comments to blocking issues first.", ("unit:qa/code-review",), "review comment style"),
    ("WS-FIELD-CODE name the failing command before the fix.", ("field:code",), "code habit"),
    ("WS-FIELD-DOCS lead every section with its claim.", ("field:docs",), "docs habit"),
    ("WS-FRAME-UNIT lead with the intent in one sentence.", ("unit:plan/frame",), "frame habit"),
    ("WS-UNTAGGED a preference carrying no label at all.", (), "untagged habit"),
    ("WS-REPORT-UNIT report layout: one table per result.", ("unit:editorial/report",), "report format layout"),
    ("WS-REPORT-QUERY report format: html tables, not prose.", (), "report format html"),
    ("WS-BOTH-CODE the review rule that holds for code.", ("unit:qa/code-review", "field:code"), "both code"),
    ("WS-BOTH-DOCS the review rule that holds for docs only.", ("unit:qa/code-review", "field:docs"), "both docs"),
    ("WS-FRAME-DOCS a frame rule written for docs work.", ("unit:plan/frame", "field:docs"), "frame docs"),
)
LINE = re.compile(r"^## \[[^\]]+\] \S+ \((?:global|project)\) · matched: (?:unit:\S+|field:\S+|repo:\S+|query)"
                  r"(?:, (?:unit:\S+|field:\S+|repo:\S+))*(?: · (?:direct|observed))?$")


def _wrapper(harness):
    spec = importlib.util.spec_from_file_location(
        f"{harness}_work_style_fixture", ROOT / f"adapters/{harness}/bin/dispatch-headless.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WorkStylePromptTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ws-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / "x").write_text("x")
        self.art = self.tmp / ".agent_reports"
        self.art.mkdir()
        self.store = self.tmp / "store"
        self.store.mkdir()
        patcher = mock.patch.dict(os.environ, {"MEM_STORE": str(self.store)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for body, topics, headline in RECORDS:
            cmd = [sys.executable, str(MEM), "add", "durable", "preference", body, "--scope", "global",
                   "--headline", headline]
            for topic in topics:
                cmd += ["--topic", topic]
            subprocess.run(cmd, cwd=self.repo, check=True, capture_output=True, env=dict(os.environ))

    def route(self, nodes=None, field="code"):
        path = self.tmp / f"route{len(list(self.tmp.glob('route*.json')))}.json"
        route = {"nodes": nodes or [{"id": "plan", "dispatch_depth": 2}]}
        if field:
            route["field"] = field
        path.write_text(json.dumps(route), encoding="utf-8")
        return path

    def prompt(self, harness, *, unit, worker_type, depth=2, node="impl-review", route=None, extra=(),
               before=False):
        """The prompt the wrapper builds; ``before`` is the same prompt with the work-style section never added."""
        wrapper = _wrapper(harness)
        if before:
            wrapper.unit_bootstrap_prompt = lambda *a, **k: ""
        argv = ["--worktree", str(self.repo), "--slug", "ws", "--capability", "autopilot-code",
                "--capability-mode", "dev", "--worker-type", worker_type, "--dispatch-depth", str(depth),
                "--owner", "autopilot-code", "--assigned-contract", "code-execute", "--route-node", node,
                "--attempt-id", "att-ws", "--foreground-timeout", "600", "--prompt-text", "do the assigned work",
                "--qa", "quick", "--intensity", "quick", *extra]
        if unit:
            argv += ["--unit", unit]
        if route is not None:
            argv += ["--route-file", str(route)]
        args = wrapper.parser().parse_args(argv)
        args.artifact_root = str(self.art)
        if not getattr(args, "agent_home", None):
            args.agent_home = str(self.tmp / "agent-home")
        if harness == "opencode":
            return wrapper.prompt(args)[0], wrapper
        return wrapper.dispatch_prompt(args, ("do the assigned work", "inline"))[0], wrapper

    def add(self, body, *topics, scope="global"):
        cmd = [sys.executable, str(MEM), "add", "durable", "preference", body, "--scope", scope, "--headline", body[:30]]
        for topic in topics:
            cmd += ["--topic", topic]
        subprocess.run(cmd, cwd=self.repo, check=True, capture_output=True, env=dict(os.environ))

    @classmethod
    def records(cls, prompt):
        """``[(body or title, its title)]`` of the records a prompt carries; a body's title is its id."""
        out = []
        for line in cls.section(prompt).splitlines():
            if line.startswith("## ["):
                out.append(("body", line.split()[2]))
            elif line.startswith("- ["):
                out.append(("title", " ".join(line.split(" · matched: ")[0].split()[3:])))
        return out

    @staticmethod
    def section(prompt):
        start = prompt.index(SECTION)
        end = prompt.find("Assignment:", start)
        return prompt[start:end if end > 0 else len(prompt)]

    def test_a_record_stating_unit_and_field_needs_both_when_the_worker_knows_both_and_one_when_it_knows_one(self):
        code, docs = self.route(), self.route(field="docs")
        for harness in HARNESSES:
            review, _ = self.prompt(harness, unit="qa/code-review", worker_type="review", route=code)
            self.assertIn("WS-BOTH-CODE", review, harness)
            self.assertNotIn("WS-BOTH-DOCS", review)             # its field is another one
            other, _ = self.prompt(harness, unit="qa/code-review", worker_type="review", route=docs)
            self.assertIn("WS-BOTH-DOCS", other, harness)
            self.assertNotIn("WS-BOTH-CODE", other)
            one_shot = self.route(nodes=[{"id": "one-shot", "dispatch_depth": 1, "unit": "_kernel/owner"}])
            solo, _ = self.prompt(harness, unit="_kernel/owner", worker_type="owner", depth=1, node="one-shot",
                                  route=one_shot)
            self.assertIn("WS-BOTH-CODE", solo, harness)         # no unit known: the unit condition does not drop it
            self.assertNotIn("WS-BOTH-DOCS", solo)
            frame, _ = self.prompt(harness, unit=None, worker_type="frame", depth=1, node="frame",
                                   route=self.route(field=None))
            self.assertIn("WS-FRAME-DOCS", frame, harness)       # no field known: it still arrives
            self.assertNotIn("WS-BOTH-CODE", frame)

    def test_every_record_line_says_what_it_matched_in_the_same_shape_for_every_kind_of_worker(self):
        one_shot = self.route(nodes=[{"id": "one-shot", "dispatch_depth": 1, "unit": "_kernel/owner"}])
        for harness in HARNESSES:
            shapes = []
            for kwargs in (dict(unit="qa/code-review", worker_type="review", route=self.route()),
                           dict(unit="dev/frontend", worker_type="stage", route=self.route(), node="execute"),
                           dict(unit="_kernel/owner", worker_type="owner", depth=1, node="one-shot", route=one_shot),
                           dict(unit=None, worker_type="frame", depth=1, node="frame", route=self.route(field=None)),
                           dict(unit="editorial/report", worker_type="stage", route=self.route(), node="report")):
                prompt, _ = self.prompt(harness, **kwargs)
                lines = [ln for ln in self.section(prompt).splitlines() if ln.startswith("## [")]
                self.assertTrue(lines, (harness, kwargs["worker_type"]))
                for line in lines:
                    self.assertRegex(line, LINE)
                shapes.append(lines)
            self.assertIn("matched: unit:qa/code-review, field:code", "\n".join(shapes[0]))
            self.assertIn("matched: field:code", "\n".join(shapes[1]))
            self.assertIn("matched: query", "\n".join(shapes[4]))

    def test_a_one_shot_owner_with_a_review_sibling_still_gets_its_field_and_a_frame_uses_a_field_hint(self):
        sibling = self.route(nodes=[{"id": "impl-review", "dispatch_depth": 2, "unit": "qa/code-review"},
                                    {"id": "one-shot", "dispatch_depth": 1, "unit": "_kernel/owner"}])
        conductor = self.route(nodes=[{"id": "plan", "dispatch_depth": 2}, {"id": "execute", "dispatch_depth": 2}])
        hinted = self.tmp / "hinted.json"
        hinted.write_text(json.dumps({"nodes": [{"id": "frame", "dispatch_depth": 1}],
                                      "work_request": {"routing_hints": {"field": "docs"}}}), encoding="utf-8")
        for harness in HARNESSES:
            solo, _ = self.prompt(harness, unit="_kernel/owner", worker_type="owner", depth=1, node="one-shot",
                                  route=sibling)
            self.assertIn("WS-FIELD-CODE", solo, harness)
            lead, _ = self.prompt(harness, unit=None, worker_type="owner", depth=1, node="", route=conductor)
            self.assertEqual([kind for kind, _ in self.records(lead)], ["title", "title"], harness)
            frame, _ = self.prompt(harness, unit=None, worker_type="frame", depth=1, node="frame", route=hinted)
            self.assertIn("WS-FIELD-DOCS", frame, harness)        # the caller's field hint
            self.assertNotIn("WS-FIELD-CODE", frame)
            plain, _ = self.prompt(harness, unit=None, worker_type="frame", depth=1, node="frame",
                                   route=self.route(field=None))
            self.assertNotIn("WS-FIELD-DOCS", plain)               # no hint: field stays unknown

    def test_a_declared_query_never_brings_back_a_record_its_conditions_exclude(self):
        self.add("WS-Q-WRONG-FIELD report format html tables layout.", "field:docs")
        self.add("WS-Q-WRONG-REPO report format html tables layout.", "repo:git:example.invalid/o/r")
        self.add("WS-Q-WRONG-UNIT report format html tables layout.", "unit:editorial/polish")
        self.add("WS-Q-FREE report format html tables layout, no condition.")
        for harness in HARNESSES:
            prompt, _ = self.prompt(harness, unit="editorial/report", worker_type="stage", route=self.route(), node="report")
            self.assertIn("WS-Q-FREE", prompt, harness)
            for wrong in ("WS-Q-WRONG-FIELD", "WS-Q-WRONG-REPO", "WS-Q-WRONG-UNIT"):
                self.assertNotIn(wrong, prompt)

    def test_a_record_for_one_repository_reaches_only_that_repository(self):
        self.add("WS-PROJECT-ROW a project-scope row to read the key from.", "field:code", scope="project")
        key = sqlite3.connect(self.store / "memory.db").execute(
            "select cwd_origin from records where body like 'WS-PROJECT-ROW%'").fetchone()[0]
        self.add("WS-REPO-HERE holds in this repository only.", "field:code", "repo:" + key)
        self.add("WS-REPO-ELSEWHERE holds in another repository only.", "field:code", "repo:git:example.invalid/o/r")
        for harness in HARNESSES:
            prompt, _ = self.prompt(harness, unit="dev/frontend", worker_type="stage", route=self.route(), node="execute")
            self.assertIn("WS-REPO-HERE", prompt, harness)
            self.assertNotIn("WS-REPO-ELSEWHERE", prompt)
            self.assertIn("matched: field:code, repo:sha256:", prompt)

    def test_a_staged_unit_gets_its_unit_and_field_records_first_and_only_those(self):
        route = self.route()
        seen = {}
        for harness in HARNESSES:
            prompt, _ = self.prompt(harness, unit="qa/code-review", worker_type="review", route=route)
            seen[harness] = prompt
            self.assertEqual(prompt.count(SECTION), 1, harness)
            section = prompt[prompt.index(SECTION):prompt.index("Assignment:")]
            self.assertIn("WS-UNIT", section)
            self.assertIn("WS-FIELD-CODE", section)
            self.assertLess(section.index("WS-UNIT"), section.index("WS-FIELD-CODE"))
            for absent in ("WS-FIELD-DOCS", "WS-UNTAGGED", "WS-REPORT"):
                self.assertNotIn(absent, prompt)
            self.assertIn("do not write, curate, or sync memory", section)
            self.assertNotIn("format follows", section)
            self.assertLess(prompt.index("Unit: qa/code-review"), prompt.index(SECTION))
        sections = {h: p[p.index(SECTION):p.index("Assignment:")] for h, p in seen.items()}
        self.assertEqual(len(set(sections.values())), 1)

    def test_an_unmoved_unit_and_a_frame_leg_get_the_field_records_and_their_own_unit_label(self):
        route = self.route()
        for harness in HARNESSES:
            prompt, _ = self.prompt(harness, unit="dev/frontend", worker_type="stage", route=route, node="execute")
            self.assertIn("WS-FIELD-CODE", prompt, harness)
            self.assertNotIn("WS-UNIT", prompt)
            frame, _ = self.prompt(harness, unit=None, worker_type="frame", depth=1, node="frame", route=route)
            self.assertIn("WS-FIELD-CODE", frame, harness)
            self.assertEqual(frame.count(SECTION), 1)
            # a real frame route seals no field: only the unit-labelled record arrives
            sealed = self.route(field=None)
            frame, _ = self.prompt(harness, unit=None, worker_type="frame", depth=1, node="frame", route=sealed)
            self.assertIn("WS-FRAME-UNIT", frame, harness)
            self.assertNotIn("WS-FIELD-CODE", frame)
            self.assertEqual(frame.count(SECTION), 1)

    def test_a_one_shot_owner_gets_the_field_records_and_a_conductor_only_the_shared_rules(self):
        one_shot = self.route(nodes=[{"id": "one-shot", "dispatch_depth": 1, "unit": "_kernel/owner"}])
        conductor = self.route(nodes=[{"id": "plan", "dispatch_depth": 2}])
        for harness in HARNESSES:
            solo, _ = self.prompt(harness, unit="_kernel/owner", worker_type="owner", depth=1, node="one-shot",
                                  route=one_shot)
            self.assertIn("WS-FIELD-CODE", solo, harness)
            self.assertNotIn("WS-UNIT", solo)
            self.assertLess(solo.index(SECTION), solo.index("Assignment:"))
            lead, _ = self.prompt(harness, unit=None, worker_type="owner", depth=1, node="", route=conductor)
            self.assertCountEqual(self.records(lead), [("title", "report format html"), ("title", "untagged habit")],
                                  harness)
            self.assertNotIn("field:", self.section(lead))

    def test_a_declared_unit_gets_old_and_new_records_once(self):
        route = self.route()
        for harness in HARNESSES:
            prompt, _ = self.prompt(harness, unit="editorial/report", worker_type="stage", route=route, node="report")
            self.assertEqual(prompt.count("WS-REPORT-UNIT"), 1, harness)
            self.assertEqual(prompt.count("WS-REPORT-QUERY"), 1, harness)
            self.assertIn("WS-FIELD-CODE", prompt)
            self.assertLess(prompt.index("WS-REPORT-UNIT"), prompt.index("WS-REPORT-QUERY"))
            self.assertIn("format follows these conventions", prompt)

    def test_a_stage_gets_the_rules_near_what_its_works_request_says_it_is_for(self):
        for n in range(12):
            self.add(f"WS-OTHER-{n:02d} 색인표 {n}번 이름은 영어로 쓴다.", "field:code")
        self.add("WS-NEAR-SLIDES 발표 슬라이드 문구는 짧은 명사구로 쓴다.", "field:code")
        self.add("WS-NEAR-PLOT 스펙트로그램 색은 어두운 바탕에 맞춘다.", "field:code")

        def work(purpose):
            path = Path(self.route())
            route = json.loads(path.read_text(encoding="utf-8"))
            route["work_request"] = {"text": f"Assignment:\nIntent: {purpose}\nWhy: 지금 것은 읽기 어렵다\nScope: src"}
            path.write_text(json.dumps(route, ensure_ascii=False), encoding="utf-8")
            return path

        slides, plot = work("발표 슬라이드의 문구를 다듬는다"), work("스펙트로그램 색을 고친다")
        for harness in HARNESSES:
            seen = {}
            for name, path in (("slides", slides), ("plot", plot)):
                execute, _ = self.prompt(harness, unit="dev/frontend", worker_type="stage", route=path, node="execute")
                test, _ = self.prompt(harness, unit="qa/test", worker_type="review", route=path, node="test")
                seen[name] = self.records(execute)
                self.assertEqual(seen[name], self.records(test), (harness, name))   # one order for one piece of work
                near, far = ("WS-NEAR-SLIDES", "WS-NEAR-PLOT") if name == "slides" else ("WS-NEAR-PLOT", "WS-NEAR-SLIDES")
                body = self.section(execute)
                self.assertIn(near, body, (harness, name))
                self.assertEqual(seen[name][0][0], "body")
                self.assertTrue(body.index(near) < body.index("WS-OTHER") and (far not in body or body.index(near) < body.index(far)),
                                (harness, name))
            self.assertNotEqual(seen["slides"][0], seen["plot"][0], harness)

    def test_a_worker_no_label_matches_gets_the_users_shared_rules_the_same_in_every_harness(self):
        self.add("WS-EVERYONE say what was not checked.", "audience:all")
        self.add("WS-MAIN-ONLY ask in the panel.", "audience:main")
        lab = self.route(field="lab")              # no record carries unit general/explore or field lab
        conductor = self.route(nodes=[{"id": "plan", "dispatch_depth": 2}])
        for kwargs in (dict(unit="general/explore", worker_type="support", route=lab, node="unit"),
                       dict(unit=None, worker_type="owner", depth=1, node="", route=conductor)):
            sections = set()
            for harness in HARNESSES:
                prompt, _ = self.prompt(harness, **kwargs)
                section = self.section(prompt)
                sections.add(section)
                self.assertIn("matched: audience:all", section)
                self.assertIn("  WS-EVERYONE say what was not checked.", section)
                self.assertNotIn("WS-MAIN-ONLY", prompt)
                self.assertCountEqual([title for kind, title in self.records(prompt) if kind == "title"],
                                      ["report format html", "untagged habit"])
                # the reader sees reference material before the task, never a task
                self.assertLess(prompt.index(SECTION), prompt.index("Assignment:"))
                self.assertIn("reference only; apply only what fits your assignment", section)
                self.assertIn("not overriding the assignment", section)
            self.assertEqual(len(sections), 1)

    def test_no_record_or_a_failing_mem_leaves_the_prompt_byte_for_byte_as_it_was(self):
        route = self.route(field="lab")
        broken = self.tmp / "broken-store"
        broken.write_text("not a directory")
        for harness in HARNESSES:
            for store in (broken, self.tmp / "missing"):
                with mock.patch.dict(os.environ, {"MEM_STORE": str(store)}):
                    now, _ = self.prompt(harness, unit="qa/test", worker_type="review", route=route, node="test")
                    before, _ = self.prompt(harness, unit="qa/test", worker_type="review", route=route, node="test",
                                            before=True)
                self.assertEqual(now, before, (harness, store))
                self.assertNotIn(SECTION, now)
        import worker_bootstrap as wb
        args = type("A", (), {"worker_type": "review", "unit": "qa/test", "route_file": str(route),
                              "worktree": str(self.repo), "completion_gate": None})()
        started = time.monotonic()
        with mock.patch("subprocess.run", side_effect=OSError("no mem")):
            self.assertEqual(wb.unit_bootstrap_prompt(args, "t", dict(os.environ)), "")
        self.assertLess(time.monotonic() - started, 1)


if __name__ == "__main__":
    unittest.main()
