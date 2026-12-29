#!/usr/bin/env python3
"""Hermetic unit tests — tools/fleet registry-home split (Phase A), cwd-fallback
enrichment (Phase B), claude.py runtime-home (Phase C). Stdlib unittest, zero external
deps. Every OS/process access is monkeypatched (unittest.mock) — no test here touches the
real ps/proc/home.

Runnable directly (`python3 tools/fleet/tests/test_dispatch.py`) or via
`python3 -m unittest` / `python3 -m unittest fleet.tests.test_dispatch -v` (from `tools/`).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Make `tools/` importable so `from fleet.collectors import ...` resolves regardless of
# invocation style. This file lives one level deeper than fleet.py
# (tools/fleet/tests/test_dispatch.py vs tools/fleet/fleet.py), so THREE dirname() hops
# (mirroring fleet.py:20's two-hop insert) reach `tools/`.
_TOOLS_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from fleet.collectors import dispatch  # noqa: E402
from fleet.collectors import claude    # noqa: E402
from fleet.collectors import opencode  # noqa: E402
from fleet.collectors import usage_api  # noqa: E402
from fleet import render             # noqa: E402
from fleet import projection         # noqa: E402
from fleet import route              # noqa: E402
from fleet import collectors as fleet_collectors  # noqa: E402
from fleet.model import ATTEMPT_CLASSIFIER_SOURCE, DispatchJob, Session  # noqa: E402
from fleet.tests.snapshot_fixture import build_observed_lines, draw_observed
sys.path.append(str(Path(__file__).resolve().parents[3] / "utilities"))  # split_module_fixture
from split_module_fixture import patch_split  # noqa: E402

REAL = os.path.join(os.path.dirname(__file__), "fixtures", "route", "real_claude_staged.json")
COMPOSED = os.path.join(os.path.dirname(__file__), "fixtures", "route", "synth_composed_survey.json")


class RuntimeRootSeparationTest(unittest.TestCase):

    def test_degradation_reader_consumes_maximum_candidate_row_and_partial_tail(self):
        sys.path.insert(0, str(Path(_TOOLS_DIR).parent / 'utilities'))
        from dispatch_degradation import record_degradation
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / 'state'
            jobs = state / 'jobs.log'
            shard = state / 'degradations'
            shard.mkdir(parents=True)
            path = shard / 'rt-large.jsonl'
            path.write_bytes(b'malformed old row\n' * 5000)
            candidates = [dict(ordinal=n, tuple='t'*160, attempted=True,
                               attempt_id='a'*120, exit='65', reason='r'*160,
                               detail='cherry-pick') for n in range(32)]
            written = record_degradation(
                jobs=str(jobs), route_id='rt-large', route_node='execute',
                route_hash='sha256:fixture', dispatch_depth=2,
                writer='stage-dispatch-fallback.py', candidate_outcomes=candidates)
            self.assertEqual(Path(written), path)
            last = path.read_bytes().splitlines()[-1]
            self.assertGreater(len(last), 16*1024)
            with path.open('ab') as out:
                out.write(b'\xe2\x98')  # an incomplete UTF-8 append is not a record
            job = DispatchJob(key='code', slug='large', route_id='rt-large')
            job._registry_path = str(jobs)
            rows = dispatch._scan_degradations({'rt-large'}, agent_home=td, jobs=[job])
            self.assertEqual(len(rows['rt-large']), 1)
            self.assertEqual(rows['rt-large'][0]['candidate_outcomes'], candidates)

    def test_claude_credentials_ignore_harness_source_root(self):
        with mock.patch.dict(os.environ, {
            "AGENT_HOME": "/release/hearting",
            "CLAUDE_CONFIG_DIR": "/runtime/claude",
        }, clear=False):
            self.assertEqual(usage_api._home(), "/runtime/claude")

    def test_degradation_reader_uses_row_registry_state_root(self):
        with tempfile.TemporaryDirectory() as td:
            launch = os.path.join(td, "release")
            state = os.path.join(td, "state")
            observer = os.path.join(td, "observer")
            shard = os.path.join(state, "degradations")
            os.makedirs(shard)
            os.makedirs(launch)
            os.makedirs(observer)
            event = {
                "schema_version": 1,
                "kind": "degradation",
                "ts": 1.0,
                "route_id": "rt-sealed",
                "route_node": "execute",
                "route_hash": "h",
                "dispatch_depth": 2,
                "fallback_hop": "inline",
                "execution_surface": "inline",
                "writer": "stage-dispatch-fallback.py",
                "event_id": "dg-sealed",
            }
            with open(os.path.join(shard, "rt-sealed.jsonl"), "w", encoding="utf-8") as out:
                out.write(json.dumps(event) + "\n")
            job = DispatchJob(key="code", slug="sealed", route_id="rt-sealed")
            job._launch_home = launch
            job._registry_path = os.path.join(state, "jobs.log")
            rows = dispatch._scan_degradations(
                {"rt-sealed"}, agent_home=observer, jobs=[job]
            )
            self.assertEqual(rows["rt-sealed"][0]["event_id"], "dg-sealed")


class InheritedCanonicalOwnerRouteTest(unittest.TestCase):
    """The collector and projection must share the inherited registry path."""

    def test_two_harness_homes_follow_one_inherited_owner_route_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / "canonical" / "jobs.log"
            source_path = root / "source.route.json"
            target_path = root / "target.route.json"
            source = route.load(REAL)
            target = route.load(COMPOSED)
            source_path.write_text(json.dumps(source), encoding="utf-8")
            target_path.write_text(json.dumps(target), encoding="utf-8")
            owner_attempt = "att-inherited-canonical-owner"
            metadata = ",".join((
                "capability=autopilot-code", "capability_mode=debug",
                "attempt_schema_version=2", "dispatch_depth=1", "depth=1",
                "transport=headless", "execution_surface=registered-headless",
                "registered_worker=1", "fallback_hop=same-harness-headless",
                "worker_type=owner", "unit=_kernel/owner", "owner=autopilot-code",
                "attempt_id=" + owner_attempt,
                "owner_route_file=" + str(source_path),
                "owner_route_id=" + source["route_id"],
                "owner_route_hash=" + source["route_hash"],
            ))
            jobs.parent.mkdir(parents=True)
            jobs.write_text(
                "2099-01-01T00:00:00Z\topen\trepo\t%s\towner\t%s\n"
                % (root, metadata), encoding="utf-8"
            )
            homes = []
            for name in ("codex", "claude"):
                home = root / (name + "-home")
                (home / "core").mkdir(parents=True)
                (home / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
                homes.append(home)

            observed = []
            class Binding:
                def __init__(self, route_file, route_id, route_hash):
                    self.route_file, self.route_id, self.route_hash = route_file, route_id, route_hash
            class OwnerRouteState:
                OwnerRouteBinding = Binding
                def resolve_owner_route_lifecycle(self, path, *, owner_attempt_id,
                                                  sealed_binding=None):
                    self.asserted_path = str(path)
                    if Path(path).read_text(encoding="utf-8") == "":
                        raise AssertionError("canonical registry was not read")
                    return Binding(str(target_path), target["route_id"], target["route_hash"]), \
                        "owner-route-advance-current"
            state = OwnerRouteState()
            for home in homes:
                env = {
                    "HOME": str(home), "AGENT_HOME": str(home),
                    "AGENT_DISPATCH_JOBS": str(jobs),
                }
                with mock.patch.dict(os.environ, env, clear=True), \
                     mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
                     mock.patch.object(dispatch, "_dispatch_liveness", return_value="working"):
                    self.assertEqual(dispatch._candidate_jobs_paths(), [str(jobs)])
                    collected = dispatch.collect()
                    self.assertEqual(len(collected), 1)
                    with mock.patch.object(projection, "_owner_route_binding_module", return_value=state):
                        projection.attach_projections(
                            [], collected,
                            route_records={source["route_id"]: source, target["route_id"]: target},
                            now=100.0,
                        )
                owner = collected[0]
                observed.append((owner._registry_path, owner.work_projection.route_id))

            self.assertEqual(observed, [(str(jobs), target["route_id"])] * 2)


# --- B-3/B-14 (Slice 2): Fleet reader's _route_state_roots must observe the
# same dangling-registry classification as capability-route.py's continuation
# resolver and the registry/route readers -- exact canonical row, no
# duplicates, and a preserved row-owned `[:1]` for exact/aliased rows.
class RouteStateRootsDanglingRegistryTest(unittest.TestCase):

    def _write_completed_alias(self, stable_dispatch_dir, legacy_jobs, stable_jobs):
        stable_dispatch_dir.mkdir(parents=True, exist_ok=True)
        journal = stable_dispatch_dir / "migration-journal.jsonl"
        # Round-1 hardening (`_alias_record_valid`) rejects any digest that is
        # not an exact `sha256:<64 hex>`; a bare "deadbeef" fixture would make
        # this test measure the rejection path instead of the alias path.
        import hashlib
        def _digest(seed):
            return "sha256:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()
        record = {
            "record_version": 1,
            "status": "completed",
            "legacy_jobs_identity": {
                "path": str(Path(legacy_jobs).resolve(strict=False)),
                "content_digest": _digest(str(legacy_jobs)),
            },
            "stable_jobs_identity": {
                "path": str(Path(stable_jobs).resolve(strict=False)),
                "content_digest": _digest(str(stable_jobs)),
            },
            "source_digest": _digest("source"),
            "target_digest": _digest("target"),
        }
        with open(journal, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def test_exact_row_registry_stays_one_root(self):
        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "release" / ".dispatch"
            live.mkdir(parents=True)
            jobs = live / "jobs.log"
            jobs.write_text("", encoding="utf-8")
            job = DispatchJob(key="code", slug="live-row", route_id="rt-exact")
            job._launch_home = str(Path(td) / "release")
            job._registry_path = str(jobs)
            roots = route._route_state_roots("rt-exact", [job])
        self.assertEqual(roots, [os.path.realpath(str(live))])

    def test_dangling_row_with_completed_alias_resolves_to_one_stable_root(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"HARNESS_STATE_ROOT": os.path.join(td, "state")}, clear=False
        ):
            pruned_release = Path(td) / "pruned-release" / ".dispatch"
            legacy_jobs = pruned_release / "jobs.log"  # parent never created: pruned
            stable_dispatch = Path(td) / "state" / "dispatch"
            stable_jobs = stable_dispatch / "jobs.log"
            stable_dispatch.mkdir(parents=True)
            stable_jobs.write_text("", encoding="utf-8")
            self._write_completed_alias(stable_dispatch, legacy_jobs, stable_jobs)
            job = DispatchJob(key="code", slug="aliased-row", route_id="rt-aliased")
            job._launch_home = str(Path(td) / "pruned-release")
            job._registry_path = str(legacy_jobs)
            roots = route._route_state_roots("rt-aliased", [job])
        self.assertEqual(roots, [os.path.realpath(str(stable_dispatch))])

    def test_dangling_row_without_alias_uses_full_compat_window(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"HARNESS_STATE_ROOT": os.path.join(td, "state")}, clear=False
        ):
            pruned_release = Path(td) / "pruned-release" / ".dispatch"
            legacy_jobs = pruned_release / "jobs.log"  # parent never created, no alias
            job = DispatchJob(key="code", slug="dangling-row", route_id="rt-dangling")
            job._launch_home = str(Path(td) / "pruned-release")
            job._registry_path = str(legacy_jobs)
            roots = route._route_state_roots("rt-dangling", [job])
        # No completed alias and the compat window is open (default): the same
        # governor/liveness common helper (dispatch_state_roots) supplies every
        # read candidate instead of collapsing to a single unproven root.
        self.assertGreater(len(roots), 1)
        self.assertEqual(len(roots), len(set(roots)))


class RenderDispatchPresentationTest(unittest.TestCase):

    def test_inline_marker_gate_counts_as_group_gate_pass(self):
        nodes = [
            {"id": "frame-a", "parallel_group": "frame", "gate_passed": True},
            {
                "id": "frame-b",
                "parallel_group": "frame",
                "gate_passed": True,
                "execution_surface": "inline",
            },
            {"id": "frame-c", "parallel_group": "frame", "gate_passed": True},
        ]
        collapsed = render._collapse_parallel_nodes(nodes)
        group = next(node for node in collapsed if node["id"] == "frame(3-way)")
        self.assertTrue(group["gate_passed"])

    def test_registry_split_is_rendered_as_an_explicit_warning(self):
        job = DispatchJob(
            key="code", slug="split-owner", cwd="/work/repo", harness="codex",
            depth=1, dispatch_depth=1, liveness="working", note="registry-split",
        )
        lines = build_observed_lines([], [job], section="dispatch", narrow=False,
                                    malformed=0, layout="wide")
        text = "\n".join("".join(part for part, _key in line) for line in lines if line)
        self.assertIn("registry-split", text)

    def test_cross_harness_child_does_not_inherit_parent_model(self):
        parent = Session(harness="codex", pid=1, cwd="/work/repo",
                         session_id="codex-parent", slug="repo", model="gpt-5.6-sol",
                         effort="xhigh", liveness="working")
        child = DispatchJob(key="audit", slug="claude-child", cwd="/work/child",
                            parent_sid="codex-parent", is_child=True, harness="claude",
                            mode="qa/code-review", liveness="working")

        lines = build_observed_lines([parent], [child], section="both", narrow=False,
                                    malformed=0, layout="wide")
        text = "\n".join("".join(part for part, _key in line) for line in lines if line)

        self.assertEqual(text.count("gpt-5.6-sol"), 1)

    def test_depth_prefixes_keep_legacy_shape_outside_nested_card(self):
        # F-64c (v49, user 2026-08-05 "depth=1을 조금 앞당겨서 들여쓰기 폭을 줄이고
        # 세로선은 그 아래 depth=2에 대해서만"): depth-1 sits arrowless at a shallow
        # 2-cell inset (its unit mark is the hanging rail, painted by the assembler);
        # depth≥2 keeps the ↳ spawn arrow three cells deeper per level. (An explicit
        # `d1`/`d2` depth token was tried and reverted 2026-08-13 — no user request,
        # user found it noisy; depth stays positional.)
        top = DispatchJob(key="code", slug="top", depth=1)
        nested = DispatchJob(key="code", slug="nested", depth=2)

        # user 2026-08-14 "테두리를 좌우 한칸씩 여백을 더": a BOXED row (depth-1 owner
        # and everything inside its card) carries `_CARD_INSET` extra columns so the
        # frame lands one cell inside a plain group row.
        boxed = 4 + render._CARD_INSET
        self.assertEqual(render._dispatch_prefix(top), " " * boxed)
        self.assertEqual(render._dispatch_prefix(nested, in_card=True), " " * boxed)
        # Un-boxed rows keep the legacy ladder: an orphan is never framed, so its `··`
        # mark stays on the original 4-cell seat, and an out-of-card depth-2 row keeps
        # the 8-cell step.
        self.assertEqual(render._dispatch_prefix(nested), "        ")
        self.assertEqual(len(render._dispatch_prefix(nested)), 8)
        self.assertEqual(render._dispatch_prefix(top, orphan=True), "··  ")

    def _rail_fixture(self, owner_liveness="working", leg_liveness="working"):
        parent = Session(harness="claude", pid=1, cwd="/work/repo", session_id="sid-1",
                         slug="repo", model="Fable 5", effort="xhigh", liveness="working")
        d1 = DispatchJob(key="code", slug="rail-owner", cwd="/work/repo",
                         parent_sid="sid-1", is_child=True, harness="claude", depth=1,
                         model="Opus 5", effort="xhigh", liveness=owner_liveness,
                         stage="execute", elapsed_min=35,
                         summary="harvesting", summary_ts=None)
        d2 = DispatchJob(key="code", slug="rail-leg", cwd="/work/repo",
                         parent_slug="rail-owner", harness="claude", depth=2,
                         model="Opus 5", effort="xhigh", liveness=leg_liveness,
                         stage="running", elapsed_min=5)
        return parent, d1, d2

    def _rail_lines(self, blink=True, owner_liveness="working", layout="wide",
                    leg_liveness="working"):
        parent, d1, d2 = self._rail_fixture(owner_liveness, leg_liveness)
        old = render._BLINK_ON
        render._BLINK_ON = blink
        try:
            return build_observed_lines([parent], [d1, d2], section="both", narrow=False,
                                       malformed=0, layout=layout, term_width=175)
        finally:
            render._BLINK_ON = old

    @staticmethod
    def _line_with(lines, needle):
        for line in lines:
            if line and needle in "".join(p for p, _k in line):
                return line
        return None

    def test_f64c_capsule_rail_brackets_the_whole_unit_from_the_owner_row(self):
        lines = self._rail_lines()
        owner = self._line_with(lines, "rail-owner (")   # the row, not the alert line
        leg = self._line_with(lines, "rail-leg (")
        subtitle = self._line_with(lines, "harvesting")
        owner_txt = "".join(p for p, _k in owner)
        leg_txt = "".join(p for p, _k in leg)
        self.assertNotIn("↳", owner_txt)          # the depth-1 arrow stays gone
        # capsule shape (user 2026-08-05 "다시 앞으로 당겨서 depth=1까지 묶어주고" + "가장
        # 위와 가장 아래만 각각 위와 아래가 짧은 바"): owner row = top cap, middle rows =
        # full bar, last row = bottom cap.
        self.assertIn(render._RAIL_TOP, owner_txt)
        self.assertIn(render._RAIL_MID, "".join(p for p, _k in subtitle))
        self.assertIn(render._RAIL_MID, leg_txt)
        leg_index = lines.index(leg)
        self.assertTrue(any(
            render._RAIL_BOT in "".join(p for p, _k in line)
            for line in lines[leg_index + 1:] if line))
        self.assertNotIn("↳", leg_txt)            # capsule replaces the arrow ladder

    def test_f64c_childless_dispatch_card_brackets_its_context_detail(self):
        parent, d1, _d2 = self._rail_fixture()
        d1.summary = None
        lines = build_observed_lines([parent], [d1], section="both", narrow=False,
                                    malformed=0, layout="wide", term_width=175)
        owner = self._line_with(lines, "rail-owner (")
        owner_txt = "".join(p for p, _k in owner)
        self.assertIn(render._RAIL_TOP, owner_txt)
        owner_index = lines.index(owner)
        self.assertTrue(any(
            render._RAIL_BOT in "".join(p for p, _k in line)
            for line in lines[owner_index + 1:] if line
        ))

    def test_f64c_rail_blinks_in_stage_hue_only_while_working(self):
        # F-70 (user "테두리 점멸은 좀 부산스럽긴 하네. 끄자"): the frame is STEADY.
        # An active unit still owns its stage hue; the blink lives in the glyphs and
        # the breadcrumb token, not the outline.
        for blink in (True, False):
            leg = self._line_with(self._rail_lines(blink=blink), "rail-leg (")
            keys = [k for p, k in leg if p == render._RAIL_MID]
            self.assertEqual(keys, ["frm0"])
        # F-67 (user 2026-08-14 실측): the pulse keys on UNIT activity — a stale
        # owner whose stage worker still works is an ACTIVE unit, so the frame
        # keeps the stage hue instead of freezing to dim.
        for blink in (True, False):
            leg = self._line_with(
                self._rail_lines(blink=blink, owner_liveness="stale"), "rail-leg (")
            keys = [k for p, k in leg if p == render._RAIL_MID]
            self.assertEqual(keys, ["frm0"])
        # No working process anywhere in the unit → dim, never blinking.
        for blink in (True, False):
            leg = self._line_with(
                self._rail_lines(blink=blink, owner_liveness="stale",
                                 leg_liveness="idle"), "rail-leg (")
            keys = [k for p, k in leg if p == render._RAIL_MID]
            self.assertEqual(keys, ["frm_idle"])

    def test_f67_narrow_and_stack_owner_stage_pulses_from_child_activity(self):
        """The compact layouts must pass the same unit-working bit as wide.

        A stale conductor with a working depth-2 child is the real standard+ shape that
        exposed this gap: testing the frame alone would pass even if the owner's stage
        token stayed frozen.
        """
        for width, layout in ((80, "narrow"), (60, "stack")):
            with self.subTest(width=width, layout=layout):
                parent, owner, child = self._rail_fixture(owner_liveness="stale")
                owner.stage = "exec"
                for blink, expected in ((True, "stg0_on"), (False, "stg0_off")):
                    old = render._BLINK_ON
                    try:
                        render._BLINK_ON = blink
                        lines = build_observed_lines(
                            [parent], [owner, child], section="both", narrow=False,
                            malformed=0, layout=layout, term_width=width)
                    finally:
                        render._BLINK_ON = old
                    top = next(i for i, line in enumerate(lines)
                               if line and "rail-owner" in "".join(p for p, _k in line))
                    divider = next(line for line in lines[top:]
                                   if line and "├" in "".join(p for p, _k in line))
                    owner_keys = [key for _part, key in divider]
                    self.assertIn(expected, owner_keys)

    def test_f66_entire_frame_uses_the_owner_rail_color(self):
        for blink, expected in ((True, "frm0"), (False, "frm0")):
            lines = self._rail_lines(blink=blink)
            frame_keys = []
            for line in lines:
                for part, key in line or []:
                    if (part in (render._RAIL_TOP, render._RAIL_MID,
                                 render._RAIL_TOP_RIGHT, render._RAIL_RIGHT)
                            or (part.startswith(render._RAIL_BOT)
                                and part.endswith(render._RAIL_BOT_RIGHT))):
                        frame_keys.append(key)
            self.assertTrue(frame_keys)
            self.assertEqual(set(frame_keys), {expected})

    def test_f72_frame_hue_is_dim_and_never_bold(self):
        # F-72 (user 2026-08-14 "일단 테두리 dim만 하자"): the dispatch box must not
        # out-ink the main session it sits beside. Every frame key keeps its stage
        # hue but is drawn dim — and never bold, which would also change the
        # box-drawing stroke (F-68d).
        for i in range(5):
            hue, attr = render._HUE_OF["frm%d" % i]
            self.assertEqual(hue, render._HUE_OF["stg%d_on" % i][0],
                             "frame keeps the stage hue")
            self.assertTrue(attr & render._A_DIM, "frame is dim")
            self.assertFalse(attr & render._A_BOLD, "frame is never bold")
        self.assertTrue(render._HUE_OF["frm_idle"][1] & render._A_DIM)

    def test_card_border_clears_connector_and_preserves_right_edge_air(self):
        # 1008: the left inset now clears the supervisor lane; the right edge
        # retains its previous gap while the interior alone shrinks.
        self.assertEqual(render._RAIL_COL, 2 + render._OWNER_CARD_INSET)
        self.assertGreater(render._RAIL_COL, render._STEWARD_LINE_COL)
        width = 175
        old = render._TINT_OK
        render._TINT_OK = True
        try:
            box_width = render._dispatch_box_width(width, "wide")
        finally:
            render._TINT_OK = old
        # `_addline` shifts a tinted row by _INSET + _PAD_IN, and the band's last
        # paintable screen column is width - _INSET - 1.
        last_raw = width - 2 * render._INSET - render._PAD_IN - 1
        self.assertEqual(last_raw - (box_width - 1), render._CARD_EDGE_GAP)

    def test_f64c_rail_hue_mirrors_the_breadcrumb_current_token(self):
        # user 2026-08-05 "컬러 안맞는데": the rail must share the exact index the lit
        # breadcrumb token uses — route rows via _route_current_index, legacy rows via
        # the _PIPE_STAGES position, everything else the breadcrumb's stg0.
        route = [("plan", "done"), ("exec", "active"), ("test", "pending")]
        self.assertEqual(render._depth1_rail_color_index("code", "exec", route), 1)
        self.assertEqual(render._depth1_rail_color_index("code", "exec", None), 1)
        self.assertEqual(render._depth1_rail_color_index("code", "test", None), 2)
        # unknown stage → the F-11 single-lit-token path colors with stg0; so does the rail
        self.assertEqual(render._depth1_rail_color_index("code", "execute", None), 0)
        self.assertEqual(render._depth1_rail_color_index("nope", None, None), 0)

    def test_f63_capsule_frame_is_present_in_narrow_layout(self):
        lines = self._rail_lines(layout="narrow")
        joined = "".join(p for line in lines if line for p, _k in line)
        self.assertIn(render._RAIL_TOP, joined)
        self.assertIn(render._RAIL_MID, joined)
        self.assertIn(render._RAIL_BOT, joined)

    def test_f66_box_edges_align_and_depth_two_shares_owner_column(self):
        for width, layout in ((60, "stack"), (80, "narrow"), (140, "wide")):
            with self.subTest(width=width, layout=layout):
                parent, d1, d2 = self._rail_fixture()
                lines = build_observed_lines(
                    [parent], [d1, d2], section="both", narrow=False,
                    malformed=0, layout=layout, term_width=width)
                text_lines = [render._plain(line) for line in lines if line]
                top_i = next(i for i, text in enumerate(text_lines) if "╭─" in text)
                bot_i = next(i for i, text in enumerate(text_lines[top_i:], top_i)
                             if "╰" in text and text.endswith("╯"))
                card = text_lines[top_i:bot_i + 1]

                right_cols = [render._dw(text) for text in card]
                self.assertEqual(len(set(right_cols)), 1)
                self.assertLessEqual(right_cols[0], width)
                self.assertTrue(card[0].endswith("╮"))
                # Interior rows close on the frame's right edge: content rows on `│`,
                # the header divider on its tee. Alignment is already guaranteed by the
                # single-width assertion above, so this checks closure, not geometry.
                self.assertTrue(all(text.endswith(("│", "┤")) for text in card[1:-1]))
                self.assertTrue(card[-1].endswith("╯"))

                # The header divider (user 2026-08-19) appears exactly once and closes the
                # owner's own rows: everything above it is the owner, the first descendant
                # sits below it. A card with no descendants emits none at all.
                dividers = [i for i, text in enumerate(card) if text.endswith("┤")]
                self.assertEqual(len(dividers), 1)
                owner_i = next(i for i, text in enumerate(card) if "rail-owner" in text)
                child_i = next(i for i, text in enumerate(card) if "rail-leg" in text)
                self.assertLess(owner_i, dividers[0])
                self.assertLess(dividers[0], child_i)

                owner = next(text for text in card if "rail-owner" in text)
                child = next(text for text in card if "rail-leg" in text)
                # F-84: the prefix-narrowed badge keeps a guaranteed trailing
                # gap, so narrow/stack fields show the first-word badge
                # (`claude` + space, never `claude codeclaim-b`); the wide
                # layout's roomy field keeps the full `claude code`. Column
                # alignment is asserted on the badge start either way.
                badge = "claude code" if layout == "wide" else "claude "
                self.assertEqual(owner.index(badge), child.index(badge))

    def test_f66_80_and_140_have_no_overwidth_box_lines(self):
        for width, layout in ((80, "narrow"), (140, "wide")):
            with self.subTest(width=width):
                parent, d1, d2 = self._rail_fixture()
                lines = build_observed_lines(
                    [parent], [d1, d2], section="both", narrow=False,
                    malformed=0, layout=layout, term_width=width)
                framed = [render._plain(line) for line in lines if line
                          if any(mark in render._plain(line)
                                 for mark in ("╭─", "│", "╰"))]
                self.assertTrue(framed)
                self.assertFalse([text for text in framed if render._dw(text) > width])

    def test_f66_curses_painter_places_right_edge_inside_tint_band(self):
        class Screen:
            def __init__(self):
                self.calls = []

            def addstr(self, row, col, text, attr):
                self.calls.append((row, col, text, attr))

        old_tint = render._TINT_OK
        render._TINT_OK = True
        try:
            width = 140
            box_width = render._dispatch_box_width(width, "wide")
            framed = render._frame_dispatch_line(
                [(" " * 6 + "owner", None)], box_width, "top", "dim")
            screen = Screen()
            render._addline(
                screen, 0, [(render._TINT_BODY, None)] + framed, width)
        finally:
            render._TINT_OK = old_tint

        right = next((col, part) for _row, col, part, _attr in screen.calls
                     if part == render._RAIL_TOP_RIGHT)
        # F-68d: the border keeps a symmetric gap off the band edge instead of
        # sitting flush on its last column.
        self.assertEqual(right[0],
                         width - render._INSET - 1 - render._CARD_EDGE_GAP)
        self.assertEqual(render._dw(right[1]), 1)

    def test_dispatch_role_suffix_has_no_qa_token(self):
        # qa axis retired (CONVENTIONS §1.1); intensity moved to the dial's paren knob
        # group (2026-07-20 hierarchical dial) — this suffix is the ROLE tail only now.
        job = DispatchJob(key="plan", worker_role="planner", intensity="thorough")
        suffix = render._dispatch_role_suffix(job)

        self.assertEqual(suffix, "planner")
        self.assertNotIn("qa:", suffix)

    def test_dispatch_two_line_compacts_long_session_name(self):
        job = DispatchJob(
            key="code",
            slug="smoke-claude-dispatch-with-overlong-name",
            harness="claude",
            mode="qa/test",
            qa="quick",
            qa_source="jobslog",
            intensity="quick",
            worker_role="verifier",
        )
        l1, _l2 = render._dispatch_row_2line(job)
        text = "".join(part for part, _key in l1)

        self.assertIn("smoke-claude-disp…", text)
        self.assertNotIn("smoke-claude-dispatch-with-overlong-name", text)

    def test_loop_dispatch_profile_omits_duplicate_case_role(self):
        job = DispatchJob(
            key="drill",
            slug="g8_design_verifier_breakage",
            mode="loop/drill",
            worker_role="g8_design_verifier_breakage",
        )

        self.assertIsNone(render._dispatch_profile(job))

    def test_runtime_watch_loop_is_recognized(self):
        match = dispatch._LOOPS.search("bash loops/runtime-watch.sh --probe")

        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "runtime-watch")

    def test_shared_cwd_requires_exact_parent_session_id(self):
        sessions = [
            Session(harness="codex", pid=1, cwd="/work/repo",
                    session_id="codex-thread", slug="repo", liveness="working"),
            Session(harness="claude", pid=2, cwd="/work/repo",
                    session_id="claude-thread", slug="repo", liveness="idle"),
        ]

        def rendered(parent_sid):
            job = DispatchJob(key="code", slug="owner", cwd="/work/owner-wt",
                              parent_sid=parent_sid, parent_cwd="/work/repo", is_child=True,
                              harness="codex", mode="debug", qa="standard",
                              qa_source="jobslog", liveness="working")
            lines = build_observed_lines(sessions, [job], section="both", narrow=False,
                                        malformed=0, layout="wide")
            return "\n".join("".join(part for part, _key in line)
                             for line in lines if line)

        self.assertNotIn("(orphan)", rendered("codex-thread"))
        self.assertIn("(orphan)", rendered("synthetic-thread"))

    @staticmethod
    def _board_lines(session, jobs):
        # The top summary strip ("hearting …", "usage …", "fleet …") is fixed board chrome
        # unrelated to any one session/card — exclude it so a coincidental substring match
        # there (e.g. "plan quota is console-only") cannot contaminate a card-content count.
        lines = build_observed_lines([session], jobs, section="both", narrow=False,
                                    malformed=0, layout="wide")
        texts = ["".join(part for part, _key in line) for line in lines if line]
        return [t for t in texts
                if not (t.startswith("  hearting") or t.startswith("  usage")
                        or t.startswith("  fleet "))]

    def test_unresolved_owner_card_owns_unknown_stage_once(self):
        # D3/D4: a standard+ owner with no route binding at all still owns a card
        # (it is a direct dispatch child of the session), so the session row must show NO
        # stage of its own — only the card's owner row carries the single dim `—` fallback.
        # A similarly named artifact directory cannot bind this session to work.
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "plans", "2026-07-22_unresolved-parent", "execute"))
            session = Session(harness="claude", pid=500, proc_start="root", cwd=tmp,
                              session_id="sid-unresolved", slug="unresolved-parent",
                              runtime_name="unresolved-parent", liveness="working")
            owner = DispatchJob(
                key="code", slug="unresolved-owner", cwd="/work/repo",
                parent_sid="sid-unresolved", is_child=True, harness="claude",
                depth=1, worker_type="owner", intensity="standard",
                attempt_id="att-unresolved", liveness="working",
            )
            projection.attach_projections([session], [owner], now=100.0)
            self.assertIsNone(owner.work_projection.route_id)
            self.assertFalse(owner.work_projection._route_view)
            self.assertEqual(session.work_projection.source, "none")
            texts = self._board_lines(session, [owner])
        session_line = next(t for t in texts if "unresolved-parent" in t)
        self.assertNotIn("CL/", session_line)
        owner_line = next(t for t in texts if "unresolved-owner" in t)
        # The session's own would-be stage ("exec") never reaches its row.
        self.assertNotIn("exec", session_line)
        # The owner card carries exactly one dim `—` fallback token, not a blank slot.
        close = next(text for text in texts if "╰" in text)
        self.assertEqual(close.count(" — "), 1)
        segs = render._dispatch_row(owner, in_card=True, card_interior=100)
        self.assertNotIn((" : ", "dim"), segs)  # state moved off the model/identity line
        self.assertNotIn("execute", owner_line)

    def test_exact_owner_card_keeps_its_breadcrumb_with_stage_suppressed_once(self):
        # Regression companion: an exact (resolved) owner route must keep showing its own
        # breadcrumb on the card exactly as before — D3's ownership-based suppression must
        # not regress the already-working exact-route case.
        rid = route.load(REAL)["route_id"]
        session = Session(harness="claude", pid=501, proc_start="root", cwd="/work/repo",
                          session_id="sid-exact", slug="exact-parent", liveness="working")
        owner = DispatchJob(
            key="code", slug="exact-owner", cwd="/work/repo",
            parent_sid="sid-exact", is_child=True, harness="claude",
            depth=1, worker_type="owner", intensity="standard", attempt_id="att-exact",
            owner_route_file=REAL, owner_route_id=rid,
            owner_route_hash=route.load(REAL)["route_hash"], liveness="working",
        )
        child = DispatchJob(
            key="code-execute", slug="exact-child", parent_slug="exact-owner", depth=2,
            route_id=rid, route_file=REAL, route_node="execute",
            assigned_contract="code-execute", liveness="working",
        )
        projection.attach_projections([session], [owner, child], now=100.0)
        texts = self._board_lines(session, [owner, child])
        breadcrumb = [t for t in texts if "plan › execute › test › report" in t]
        self.assertEqual(len(breadcrumb), 1)
        owner_line = next(t for t in texts if "exact-owner" in t)
        self.assertNotIn("plan › execute", owner_line)


# --- D1: _registry_home() / _jobs_path() precedence ---
class IsoElapsedMinTest(unittest.TestCase):
    """Registry rows stamp `…Z`; Python < 3.11 fromisoformat rejects that suffix,
    which silently blanked every registry-sourced elapsed column (2026-08-12)."""

    def test_z_suffix_utc_timestamp_is_parsed(self):
        self.assertIsNotNone(dispatch._iso_elapsed_min("2026-08-12T00:29:57.028405Z"))

    def test_explicit_offset_timestamp_still_parses(self):
        self.assertIsNotNone(dispatch._iso_elapsed_min("2026-08-12T00:29:57+00:00"))

    def test_garbage_still_returns_none(self):
        self.assertIsNone(dispatch._iso_elapsed_min("not-a-timestamp"))


class RegistryHomeTest(unittest.TestCase):

    def test_agent_home_wins_over_claude_home(self):
        with mock.patch.dict(os.environ,
                              {"AGENT_HOME": "/agent-home", "CLAUDE_HOME": "/claude-home"},
                              clear=True):
            self.assertEqual(dispatch._registry_home(), "/agent-home")

    def test_claude_home_used_when_agent_home_absent(self):
        with mock.patch.dict(os.environ, {"CLAUDE_HOME": "/claude-home"}, clear=True):
            self.assertEqual(dispatch._registry_home(), "/claude-home")

    # The unset-env fallback chain now delegates to the one canonical resolver
    # (utilities/dispatch_contract.resolve_agent_home), which validates each
    # candidate by `core/CORE.md` presence rather than bare `isdir` — that
    # validation is exactly what closes the real defect this cycle fixes
    # (this reader used to land on an empty `~/agent_setting` with no
    # `.dispatch` at all). These fixtures build a real fake $HOME tree instead
    # of monkeypatching `os.path.isdir`/`expanduser`, since the resolver reads
    # `Path.home()` and `Path.is_file()` directly.

    def test_hearting_isdir_fallback(self):
        # Canonical linked checkout wins when no explicit home and no XDG
        # `current` pointer is configured.
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "hearting" / "core").mkdir(parents=True)
            (Path(home) / "hearting" / "core" / "CORE.md").write_text("x")
            with mock.patch.dict(
                os.environ,
                {"HOME": home, "XDG_DATA_HOME": str(Path(home) / ".local" / "share")},
                clear=True,
            ), mock.patch("pathlib.Path.home", return_value=Path(home)):
                self.assertEqual(dispatch._registry_home(), str(Path(home) / "hearting"))

    def test_agent_setting_remains_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "agent_setting" / "core").mkdir(parents=True)
            (Path(home) / "agent_setting" / "core" / "CORE.md").write_text("x")
            with mock.patch.dict(
                os.environ,
                {"HOME": home, "XDG_DATA_HOME": str(Path(home) / ".local" / "share")},
                clear=True,
            ), mock.patch("pathlib.Path.home", return_value=Path(home)):
                self.assertEqual(dispatch._registry_home(), str(Path(home) / "agent_setting"))

    def test_projection_home_is_not_an_installed_source_root(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".claude" / "core").mkdir(parents=True)
            (Path(home) / ".claude" / "core" / "CORE.md").write_text("x")
            with mock.patch.dict(
                os.environ,
                {"HOME": home, "XDG_DATA_HOME": str(Path(home) / ".local" / "share")},
                clear=True,
            ), mock.patch("pathlib.Path.home", return_value=Path(home)):
                self.assertEqual(dispatch._registry_home(), str(Path(home) / ".local/share/hearting/current"))

    def test_jobs_path_override_beats_everything(self):
        with mock.patch.dict(os.environ,
                              {"AGENT_DISPATCH_JOBS": "/env/jobs.log", "AGENT_HOME": "/agent-home"},
                              clear=True):
            self.assertEqual(dispatch._jobs_path(override="/override/jobs.log"),
                              "/override/jobs.log")

    def test_jobs_path_env_beats_registry_home(self):
        with mock.patch.dict(os.environ,
                              {"AGENT_DISPATCH_JOBS": "/env/jobs.log", "AGENT_HOME": "/agent-home"},
                              clear=True):
            self.assertEqual(dispatch._jobs_path(), "/env/jobs.log")

    def test_jobs_path_uses_registry_home(self):
        with mock.patch.dict(os.environ, {"AGENT_HOME": "/agent-home"}, clear=True):
            self.assertEqual(dispatch._jobs_path(),
                              os.path.join("/agent-home", ".dispatch", "jobs.log"))

    def test_candidate_jobs_paths_env_is_single_explicit_registry(self):
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": "/env/jobs.log"}, clear=True), \
             mock.patch("fleet.collectors.dispatch.os.path.exists", return_value=True):
            self.assertEqual(dispatch._candidate_jobs_paths(), ["/env/jobs.log"])

    def test_candidate_jobs_paths_default_adds_legacy_claude_registry(self):
        def fake_expanduser(path):
            return path.replace("~", "/home/u")

        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(dispatch, "_jobs_path",
                               return_value="/home/u/agent_setting/.dispatch/jobs.log"), \
             mock.patch("fleet.collectors.dispatch.os.path.expanduser",
                        side_effect=fake_expanduser), \
             mock.patch.object(dispatch, "_registry_file",
                               side_effect=lambda path: path == "/home/u/.claude/.dispatch/jobs.log"):
            self.assertEqual(dispatch._candidate_jobs_paths(), [
                "/home/u/agent_setting/.dispatch/jobs.log",
                "/home/u/.claude/.dispatch/jobs.log",
            ])

    def test_candidate_jobs_paths_skips_duplicate_legacy_registry(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(dispatch, "_jobs_path",
                               return_value="/home/u/.claude/.dispatch/jobs.log"), \
             mock.patch("fleet.collectors.dispatch.os.path.expanduser",
                        return_value="/home/u/.claude/.dispatch/jobs.log"), \
             mock.patch("fleet.collectors.dispatch.os.path.exists", return_value=True):
            self.assertEqual(dispatch._candidate_jobs_paths(), [
                "/home/u/.claude/.dispatch/jobs.log",
            ])

    def test_packaged_source_home_is_never_a_registry_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            release = os.path.join(tmp, "hearting", "releases", "v1")
            os.makedirs(release)
            legacy = os.path.join(tmp, ".claude", ".dispatch", "jobs.log")
            with mock.patch.dict(os.environ, {"AGENT_HOME": release}, clear=True), \
                 mock.patch.object(dispatch, "_installed_registry_paths", return_value=[]), \
                 mock.patch("fleet.collectors.dispatch.os.path.expanduser", return_value=legacy), \
                 mock.patch("fleet.collectors.dispatch.os.path.exists", return_value=False):
                self.assertEqual(dispatch._candidate_jobs_paths(), [legacy])


# --- D1b: installed per-runtime-home registries (<runtime-home>/.harness/dispatch/jobs.log)
class InstalledRuntimeRegistryTest(unittest.TestCase):
    """An activated install roots its agent home at <runtime-home>/.harness/, so its
    canonical registry is NOT <agent-home>/.dispatch/jobs.log. Fleet must read those too
    or a managed-Codex dispatch is invisible (jobs=0 + is_child session hiding)."""

    def _homes(self, tmp, present=()):
        homes = {
            "codex": os.path.join(tmp, ".codex"),
            "claude": os.path.join(tmp, ".claude"),
            "opencode": os.path.join(tmp, ".config", "opencode"),
        }
        made = {}
        for name in present:
            path = os.path.join(homes[name], ".harness", "dispatch", "jobs.log")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write("")
            made[name] = path
        return homes, made

    def _env(self, tmp, homes):
        return {
            "HOME": tmp,
            "CODEX_HOME": homes["codex"],
            "CLAUDE_CONFIG_DIR": homes["claude"],
        }

    def test_only_existing_installed_registries_are_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            homes, made = self._homes(tmp, present=("codex", "opencode"))
            with mock.patch.dict(os.environ, self._env(tmp, homes), clear=True):
                self.assertEqual(
                    dispatch._installed_registry_paths(),
                    [made["codex"], made["opencode"]],
                )

    def test_no_installed_registry_keeps_legacy_only_behavior(self):
        with tempfile.TemporaryDirectory() as tmp:
            homes, _ = self._homes(tmp)
            with mock.patch.dict(os.environ, self._env(tmp, homes), clear=True):
                self.assertEqual(dispatch._installed_registry_paths(), [])

    def test_candidate_paths_append_installed_registries(self):
        with tempfile.TemporaryDirectory() as tmp:
            homes, made = self._homes(tmp, present=("codex", "claude"))
            agent_jobs = os.path.join(tmp, "agent_setting", ".dispatch", "jobs.log")
            with mock.patch.dict(os.environ, self._env(tmp, homes), clear=True), \
                 mock.patch.object(dispatch, "_jobs_path", return_value=agent_jobs):
                self.assertEqual(dispatch._candidate_jobs_paths(), [
                    agent_jobs, made["codex"], made["claude"],
                ])

    def test_explicit_override_stays_a_single_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            homes, _ = self._homes(tmp, present=("codex",))
            with mock.patch.dict(os.environ, self._env(tmp, homes), clear=True):
                self.assertEqual(
                    dispatch._candidate_jobs_paths(override="/override/jobs.log"),
                    ["/override/jobs.log"],
                )

    def test_env_registry_stays_a_single_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            homes, _ = self._homes(tmp, present=("codex",))
            env = dict(self._env(tmp, homes), AGENT_DISPATCH_JOBS="/env/jobs.log")
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(dispatch._candidate_jobs_paths(), ["/env/jobs.log"])

    def test_installed_registry_duplicate_is_deduped_by_realpath(self):
        """CLAUDE_CONFIG_DIR pointing at the codex home must not yield the row twice."""
        with tempfile.TemporaryDirectory() as tmp:
            homes, made = self._homes(tmp, present=("codex",))
            homes["claude"] = homes["codex"]
            agent_jobs = os.path.join(tmp, "agent_setting", ".dispatch", "jobs.log")
            with mock.patch.dict(os.environ, self._env(tmp, homes), clear=True), \
                 mock.patch.object(dispatch, "_jobs_path", return_value=agent_jobs):
                self.assertEqual(dispatch._candidate_jobs_paths(),
                                 [agent_jobs, made["codex"]])

    def test_open_row_in_installed_codex_registry_becomes_a_dispatch_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            homes, made = self._homes(tmp, present=("codex",))
            with open(made["codex"], "w", encoding="utf-8") as f:
                f.write(
                    "2026-07-29T08:49:46+00:00\topen\trepo\t%s\tmanaged-child\t"
                    "capability=autopilot-code,harness=claude,dispatch_depth=1,"
                    "parent_sid=01000005-0000-7000-8000-000000000008,"
                    "attempt_id=att-installed00001\n" % tmp
                )
            agent_jobs = os.path.join(tmp, "agent_setting", ".dispatch", "jobs.log")
            with mock.patch.dict(os.environ, self._env(tmp, homes), clear=True), \
                 mock.patch.object(dispatch, "_jobs_path", return_value=agent_jobs), \
                 mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
                 mock.patch.object(dispatch, "_dispatch_liveness", return_value="working"):
                jobs = dispatch.collect()

        row = next(j for j in jobs if j.slug == "managed-child")
        self.assertEqual(row.source, "jobs")
        self.assertEqual(row.attempt_id, "att-installed00001")

    def test_parent_extinction_rows_keep_canonical_path_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            current = os.path.join(tmp, "current.jobs.log")
            legacy = os.path.join(tmp, "legacy.jobs.log")
            line = ("2026-08-01T00:00:00Z\t{status}\t/repo\t/wt\towner\t"
                    "attempt_id=att-parent,dispatch_depth=1,worker_type=owner\n")
            with open(current, "w", encoding="utf-8") as f:
                f.write(line.format(status="done"))
            with open(legacy, "w", encoding="utf-8") as f:
                f.write(line.format(status="killed"))
            rows = dispatch._parent_extinction_rows([current, legacy])
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0][1], "done")

    def test_parent_extinction_rows_preserve_same_registry_ambiguity(self):
        with tempfile.TemporaryDirectory() as tmp:
            current = os.path.join(tmp, "current.jobs.log")
            line = ("2026-08-01T00:00:00Z\t{status}\t/repo\t/wt\towner\t"
                    "attempt_id=att-parent,dispatch_depth=1,worker_type=owner\n")
            with open(current, "w", encoding="utf-8") as f:
                f.write(line.format(status="open"))
                f.write(line.format(status="done"))
            rows = dispatch._parent_extinction_rows([current])
            self.assertEqual(len(rows), 2)

    def test_collect_classifies_both_parent_extinction_children_and_protects_sibling(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            # The common parent proof scans real /proc tags beyond Fleet's
            # mocks. Keep unrelated parallel fixtures out of this identity.
            suffix = Path(tmp).name
            parent_id = f"att-parent-{suffix}"
            child_ids = (f"att-child-a-{suffix}", f"att-child-b-{suffix}")
            sibling_id = f"att-sibling-{suffix}"
            other_parent_id = f"att-other-{suffix}"
            contract = ("attempt_schema_version=2,dispatch_depth=2,transport=headless,"
                        "execution_surface=registered-headless,registered_worker=1,"
                        "fallback_hop=same-harness-headless")
            owner = ("2026-08-01T00:00:00Z\tdone\t/repo\t/wt\towner\t"
                     f"{contract},dispatch_depth=1,worker_type=owner,attempt_id={parent_id},"
                     "note=fleet-kill,pid=99999991,pid_start=1,pgid=99999991,"
                     "pid_ns=pid:[fleet],pid_observer_ns=pid:[fleet],"
                     "launch_lifecycle=foreground-scoped,launch_outcome=governed-process-reaped,"
                     "group_reap_proof=pgid-empty-v1,group_reap_pgid=99999991")
            def child(attempt, parent):
                return (f"2026-08-01T00:00:01Z\topen\t/repo\t/wt\t{attempt}\t"
                        f"{contract},route_id=rt-ghost,route_node=execute,attempt_id={attempt},"
                        "route_file=/route.json,"
                        f"parent=owner,parent_attempt_id={parent},pid=99999992,pid_start=1,"
                        "pid_scope=namespace-local,launch_lifecycle=foreground-scoped")
            Path(jobs_log).write_text("\n".join((owner, child(child_ids[0], parent_id),
                                                   child(child_ids[1], parent_id),
                                                   child(sibling_id, other_parent_id))) + "\n")
            with mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
                 mock.patch.object(dispatch, "_live_attempt_ids", return_value=set()), \
                 mock.patch.object(dispatch, "_attempt_heartbeat",
                                   side_effect=lambda job: {
                                       "updated_at": 9999999999,
                                       "attempt_id": job.attempt_id,
                                       "route_id": job.route_id,
                                       "route_node": job.route_node,
                                       # A worker-written phase: the launcher's
                                       # `launch` seed is not liveness evidence.
                                       "phase": "tool",
                                       "sequence": 1,
                                   }), \
                 mock.patch.object(dispatch, "_job_transcript_signal", return_value="working"), \
                 mock.patch.object(dispatch, "_attempt_terminal_observation", return_value=None):
                jobs = dispatch.collect(jobs_path=jobs_log)
            by_attempt = {job.attempt_id: job for job in jobs}
            for attempt in child_ids:
                self.assertEqual(by_attempt[attempt].liveness, "dead")
                self.assertEqual(by_attempt[attempt].state_evidence["attempt"]["source"], "parent")
            self.assertEqual(by_attempt[sibling_id].liveness, "working",
                             by_attempt[sibling_id].state_evidence)

    def test_collect_parent_proof_fails_closed_on_route_conflict_and_missing_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            contract = ("attempt_schema_version=2,transport=headless,"
                        "execution_surface=registered-headless,registered_worker=1,"
                        "fallback_hop=same-harness-headless")
            receipt = ("pid=99999991,pid_start=1,pgid=99999991,"
                       "pid_ns=pid:[fleet],pid_observer_ns=pid:[fleet],"
                       "launch_lifecycle=foreground-scoped,"
                       "launch_outcome=governed-process-reaped,"
                       "group_reap_proof=pgid-empty-v1,group_reap_pgid=99999991")
            owner_conflict = (
                "2026-08-01T00:00:00Z\tdone\t/repo\t/wt\towner-a\t"
                f"{contract},dispatch_depth=1,worker_type=owner,"
                f"attempt_id=att-parent-conflict,{receipt}")
            child_conflict = (
                "2026-08-01T00:00:01Z\topen\t/repo\t/wt\ttarget-conflict\t"
                f"{contract},dispatch_depth=2,route_id=rt-one,route_file=/one.json,"
                "route_node=execute,attempt_id=att-target-conflict,parent=owner-a,"
                "parent_attempt_id=att-parent-conflict,pid=99999992,pid_start=1,"
                "pid_scope=namespace-local,launch_lifecycle=foreground-scoped")
            sibling_conflict = child_conflict.replace(
                "target-conflict", "sibling-conflict").replace(
                "att-target-conflict", "att-sibling-conflict").replace(
                "rt-one,route_file=/one.json", "rt-two,route_file=/two.json")
            owner_missing = (
                "2026-08-01T00:00:03Z\tdone\t\t/wt\towner-b\t"
                f"{contract},dispatch_depth=1,worker_type=owner,"
                f"attempt_id=att-parent-missing,{receipt}")
            child_missing = (
                "2026-08-01T00:00:04Z\topen\t/repo\t/wt\ttarget-missing\t"
                f"{contract},dispatch_depth=2,route_id=rt-one,route_file=/one.json,"
                "route_node=test,attempt_id=att-target-missing,parent=owner-b,"
                "parent_attempt_id=att-parent-missing,pid=99999993,pid_start=1,"
                "pid_scope=namespace-local,launch_lifecycle=foreground-scoped")
            Path(jobs_log).write_text("\n".join((
                owner_conflict, child_conflict, sibling_conflict,
                owner_missing, child_missing,
            )) + "\n")
            with mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
                 mock.patch.object(dispatch, "_live_attempt_ids", return_value=set()), \
                 mock.patch.object(dispatch, "_attempt_heartbeat",
                                   side_effect=lambda job: {
                                       "updated_at": 9999999999,
                                       "attempt_id": job.attempt_id,
                                       "route_id": job.route_id,
                                       "route_node": job.route_node,
                                       # A worker-written phase: the launcher's
                                       # `launch` seed is not liveness evidence.
                                       "phase": "tool",
                                       "sequence": 1,
                                   }), \
                 mock.patch.object(dispatch, "_job_transcript_signal", return_value="working"), \
                 mock.patch.object(dispatch, "_attempt_terminal_observation", return_value=None):
                jobs = dispatch.collect(jobs_path=jobs_log)
            by_attempt = {job.attempt_id: job for job in jobs}
            for attempt in ("att-target-conflict", "att-target-missing"):
                self.assertEqual(by_attempt[attempt].liveness, "working")
                self.assertIsNone(
                    by_attempt[attempt].state_evidence["attempt"]["parent_extinction"]
                )


# --- D2: runtime home (_proj_home / claude._home) must NOT follow the registry home ---
class RuntimeHomeIndependenceTest(unittest.TestCase):

    def test_dispatch_proj_home_ignores_agent_home(self):
        with mock.patch.dict(os.environ, {"AGENT_HOME": "/agent-home"}, clear=True), \
             mock.patch("fleet.collectors.dispatch.os.path.expanduser",
                         side_effect=lambda p: p.replace("~", "/home/u")):
            self.assertEqual(dispatch._proj_home(), "/home/u/.claude")

    def test_claude_home_ignores_agent_home(self):
        with mock.patch.dict(os.environ, {"AGENT_HOME": "/agent-home"}, clear=True), \
             mock.patch("fleet.collectors.claude.os.path.expanduser",
                         side_effect=lambda p: p.replace("~", "/home/u")):
            self.assertEqual(claude._home(), "/home/u/.claude")

    def test_dispatch_proj_home_honors_claude_config_dir(self):
        with mock.patch.dict(os.environ,
                              {"AGENT_HOME": "/agent-home", "CLAUDE_CONFIG_DIR": "/cfg"},
                              clear=True):
            self.assertEqual(dispatch._proj_home(), "/cfg")

    def test_claude_home_honors_claude_config_dir(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/cfg"}, clear=True):
            self.assertEqual(claude._home(), "/cfg")


class RegistrySplitVisibilityTest(unittest.TestCase):

    def test_exact_process_registry_outside_candidates_is_shown_and_marked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            canonical = root / "canonical" / "jobs.log"
            canonical.parent.mkdir()
            canonical.touch()
            split = root / "bundle" / ".dispatch" / "jobs.log"
            split.parent.mkdir(parents=True)
            attempt = "att-split-registry"
            split.write_text(
                "2026-08-11T00:00:00+00:00\topen\t/repo\t%s\tsplit-owner\t"
                "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
                "execution_surface=registered-headless,registered_worker=1,"
                "fallback_hop=same-harness-headless,capability=autopilot-code,"
                "harness=codex,worker_type=owner,launch_started=1,parent_sid=sid-real,attempt_id=%s\n"
                % (root, attempt),
                encoding="utf-8",
            )
            with mock.patch.object(dispatch, "_scan_processes", return_value=[]) as scan, \
                 mock.patch.object(dispatch, "_candidate_jobs_paths",
                                   return_value=[str(canonical)]):
                scan.observed_registries = {str(split): {attempt}}
                jobs = dispatch.collect(session_rows=[Session(harness="claude", pid=1,
                                                              session_id="sid-real")])

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].attempt_id, attempt)
        self.assertEqual(jobs[0].note, "registry-split")
        self.assertEqual(
            dispatch.collect.last_registry_splits,
            {str(split): [attempt]},
        )

    def test_unproven_process_registry_path_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jobs.log"
            path.write_text("", encoding="utf-8")
            result = dispatch._validated_split_registry_paths(
                [], {str(path): {"att-not-present"}}
            )
        self.assertEqual(result, {})

    def test_fixture_parent_and_parentless_rows_are_not_visibility_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jobs.log"
            for parent in ("fixture-session", "", "sid-real-extra"):
                with self.subTest(parent=parent):
                    path.write_text(
                        "2026-10-08T00:00:00Z\topen\t/repo\t/wt\tfixture\t"
                        "attempt_id=att-fixture,parent_sid=%s\n" % parent)
                    result = dispatch._validated_split_registry_paths(
                        [], {str(path): {"att-fixture"}},
                        [Session(harness="opencode", pid=1, session_id="sid-real")])
                    self.assertEqual(result, {})

    def test_only_exact_observed_attempts_with_current_real_parents_are_shown(self):
        with tempfile.TemporaryDirectory() as tmp:
            canonical = Path(tmp) / "canonical.log"
            canonical.touch()
            split = Path(tmp) / "split.log"
            base = ("2026-10-08T00:00:00Z\topen\t/repo\t/wt\t%s\t"
                    "attempt_schema_version=2,dispatch_depth=1,harness=codex,"
                    "worker_type=owner,attempt_id=%s,parent_sid=%s\n")
            split.write_text(
                base % ("real", "att-real", "sid-real")
                + base % ("fixture", "att-fixture", "fixture-session")
                + base % ("unobserved", "att-unobserved", "sid-real")
                + base % ("changed", "att-changed", "sid-real")
                + base % ("changed", "att-changed", "fixture-session"))
            with mock.patch.object(dispatch, "_scan_processes", return_value=[]) as scan, \
                 mock.patch.object(dispatch, "_candidate_jobs_paths",
                                   return_value=[str(canonical)]):
                scan.observed_registries = {str(split): {"att-real", "att-fixture", "att-changed"}}
                jobs = dispatch.collect(session_rows=[Session(harness="opencode", pid=1,
                                                              session_id="sid-real")])
            self.assertEqual([j.attempt_id for j in jobs], ["att-real"])
            self.assertEqual(jobs[0].note, "registry-split")

    def test_canonical_jobs_keep_orphans_without_a_visible_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            canonical = Path(tmp) / "jobs.log"
            canonical.write_text(
                "2026-10-08T00:00:00Z\topen\t/repo\t/wt\treal-orphan\t"
                "attempt_schema_version=2,dispatch_depth=1,harness=codex,"
                "worker_type=owner,attempt_id=att-orphan,parent_sid=missing\n")
            with mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
                 mock.patch.object(dispatch, "_candidate_jobs_paths",
                                   return_value=[str(canonical)]):
                jobs = dispatch.collect()
            self.assertEqual([j.attempt_id for j in jobs], ["att-orphan"])


class OpenCodeContextTest(unittest.TestCase):

    def test_last_request_context_uses_latest_nonzero_message_tokens(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE message (session_id text, time_updated integer, data text)")
        con.execute("INSERT INTO message VALUES (?, ?, ?)", (
            "sid", 3, '{"role":"assistant","tokens":{"input":0,"cache":{"read":0,"write":0}}}',
        ))
        con.execute("INSERT INTO message VALUES (?, ?, ?)", (
            "sid", 2, '{"role":"assistant","tokens":{"input":14,"cache":{"read":182016,"write":7},"output":703}}',
        ))

        # OpenCode 1.19.0's overflow count is input + output + cache read + cache write.
        self.assertEqual(opencode._last_request_context(con, "sid"), 182740)
        con.close()

    def test_opencode_enrich_uses_message_context_before_closing_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            con = sqlite3.connect(db)
            con.execute("""
                CREATE TABLE session (
                    id text, slug text, agent text, model text, cost real,
                    tokens_input integer, tokens_output integer, tokens_reasoning integer,
                    time_updated integer, parent_id text, directory text
                )
            """)
            con.execute("CREATE TABLE message (session_id text, time_updated integer, data text)")
            con.execute("INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                "sid", "shiny-wizard", "build", '{"id":"glm-5.2"}', 0.0,
                5862526, 0, 0, 1234567890, None, "/repo",
            ))
            con.execute("INSERT INTO message VALUES (?, ?, ?)", (
                "sid", 2, '{"role":"assistant","tokens":{"input":14,"cache":{"read":182016,"write":7},"output":703}}',
            ))
            con.commit()
            con.close()

            # Without an observed policy the catalogue window is the display denominator.
            sess = Session(harness="opencode", pid=4242, cwd="/repo", proc_start="55")
            with mock.patch.dict(os.environ, {"OPENCODE_DB": db}, clear=True), \
                 mock.patch.object(opencode, "session_of_process",
                                   return_value=("sid", "opencode-tui-selection")), \
                 mock.patch.object(opencode, "_proc_start_ticks", return_value="55"), \
                 mock.patch.object(opencode, "_model_ctx_limit", return_value=2_000_000):
                opencode.enrich(sess)
            self.assertEqual(sess.active_context_tokens, 182740)   # input+output+cache
            self.assertEqual(sess.ctx_pct, 9)
            self.assertEqual(sess.context_policy["state"], "unknown")

            # The plugin's exact chat.params record for this PID/start/session/model applies.
            from fleet.context_policy import SCHEMA, policy_path
            state = os.path.join(tmp, "state")
            env = {"OPENCODE_DB": db, "XDG_STATE_HOME": state}
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(opencode, "session_of_process",
                                   return_value=("sid", "opencode-tui-selection")), \
                 mock.patch.object(opencode, "_proc_start_ticks", return_value="55"):
                path = policy_path("opencode", pid=4242, proc_start="55")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({
                    "schema": SCHEMA, "harness": "opencode", "session_id": "sid",
                    "pid": 4242, "proc_start": "55", "attempt_id": None,
                    "model": "/glm-5.2", "observed_at": 1.0,
                    "policy": {"state": "applied", "source": "opencode-native-chat-params",
                               "runtime_version": "1.19.0", "effective_window_tokens": 2_000_000,
                               "applied_trigger_tokens": 1_827_400, "enabled": True,
                               "enforced": True}}), encoding="utf-8")
                os.chmod(path, 0o600)
                sess = Session(harness="opencode", pid=4242, cwd="/repo", proc_start="55")
                opencode.enrich(sess)
        self.assertEqual(sess.context_display_window_tokens, 1_827_400)
        self.assertEqual(sess.ctx_pct, 10)

    def _make_db(self, tmp, with_title_col):
        db = os.path.join(tmp, "opencode.db")
        con = sqlite3.connect(db)
        cols = ("id text, slug text, agent text, model text, cost real, "
                "tokens_input integer, tokens_output integer, tokens_reasoning integer, "
                "time_updated integer, parent_id text, directory text")
        if with_title_col:
            cols += ", title text"
        con.execute("CREATE TABLE session (%s)" % cols)
        vals = ["sid", "shiny-wizard", "build", '{"id":"glm-5.2"}', 0.0,
                0, 0, 0, 1234567890, None, "/repo"]
        if with_title_col:
            vals.append("개발 서버 시작")
        con.execute("INSERT INTO session VALUES (%s)" %
                     ",".join("?" * len(vals)), vals)
        con.commit()
        con.close()
        return db

    def test_opencode_enrich_ignores_native_title_when_column_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp, with_title_col=True)
            sess = Session(harness="opencode", pid=1, proc_start="1", cwd="/repo")
            with mock.patch.dict(os.environ, {"OPENCODE_DB": db}, clear=True), \
                 mock.patch.object(opencode, "session_of_process",
                                   return_value=("sid", "opencode-tui-selection")), \
                 mock.patch.object(opencode, "_proc_start_ticks", return_value="1"):
                opencode.enrich(sess)
        self.assertIsNone(sess.title)
        self.assertEqual(sess.slug, "shiny-wizard")

    def test_opencode_enrich_tolerates_missing_title_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp, with_title_col=False)
            sess = Session(harness="opencode", pid=1, proc_start="1", cwd="/repo")
            with mock.patch.dict(os.environ, {"OPENCODE_DB": db}, clear=True), \
                 mock.patch.object(opencode, "session_of_process",
                                   return_value=("sid", "opencode-tui-selection")), \
                 mock.patch.object(opencode, "_proc_start_ticks", return_value="1"):
                opencode.enrich(sess)
        self.assertIsNone(sess.title)
        self.assertEqual(sess.slug, "shiny-wizard")


# --- D3: cwd-fallback enrichment (fully hermetic) ---
class CwdFallbackEnrichmentTest(unittest.TestCase):

    def test_proc_dispatch_unit_env_is_additive_and_legacy_absence_is_none(self):
        ps_lines = ["123 claude 00:08 claude -p /autopilot-code --mode dev"]
        base_env = {
            "AGENT_SESSION_ROLE": "worker",
            "AGENT_DISPATCH_WORKER_TYPE": "stage",
            "AGENT_DISPATCH_ASSIGNED_CONTRACT": "code-test",
        }

        def scan(env):
            with mock.patch("fleet.collectors.procscan._ps_lines", return_value=ps_lines), \
                 mock.patch("fleet.collectors.dispatch.os.readlink", return_value="/tmp/unit-wt"), \
                 mock.patch("fleet.collectors.procscan.read_environ", return_value=env), \
                 mock.patch("fleet.collectors.procscan.read_proc_start", return_value="11"), \
                 mock.patch.object(dispatch, "_claude_job_model", return_value="claude-test"):
                return dispatch._scan_processes()[0]

        current = scan({**base_env, "AGENT_DISPATCH_UNIT": "verify"})
        legacy = scan(base_env)
        self.assertEqual(current.assigned_contract, "code-test")
        self.assertEqual(current.worker_type, "stage")
        self.assertEqual(current.unit, "verify")
        self.assertIsNone(legacy.unit)

    def test_mem_distiller_prompt_is_not_a_dispatch_job(self):
        ps_lines = [
            "123 claude 00:08 claude -p /autopilot-apply session summary --model opus"
        ]
        with mock.patch("fleet.collectors.procscan._ps_lines", return_value=ps_lines), \
             mock.patch("fleet.collectors.procscan.read_environ", return_value={
                 "MEM_DISTILL": "1",
                 "AGENT_DISPATCH_PARENT_SESSION_ID": "codex-parent",
             }), \
             mock.patch("fleet.collectors.dispatch.os.readlink") as m_readlink:
            jobs = dispatch._scan_processes()

        self.assertEqual(jobs, [])
        m_readlink.assert_not_called()

    def test_portable_worker_marker_marks_unregistered_loop_as_child(self):
        ps_lines = ["1002 bash 00:57 bash /home/u/.claude/loops/study.sh"]
        with mock.patch("fleet.collectors.procscan._ps_lines", return_value=ps_lines), \
             mock.patch("fleet.collectors.dispatch.os.readlink", return_value="/home/u/agent_setting"), \
             mock.patch("fleet.collectors.procscan.read_environ", return_value={
                 "AGENT_SESSION_ROLE": "worker",
                 "CLAUDECODE": "1",
             }):
            jobs = dispatch._scan_processes()
        self.assertEqual(len(jobs), 1)
        self.assertTrue(jobs[0].is_child)

    def test_proc_scanned_drill_loop_surfaces_parent_and_current_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "drill-post-phase2.log")
            with open(log_path, "w") as f:
                f.write("▶ g7_semantic_deterministic_boundary (work=/tmp/drill-g7-aaaa)\n")
                f.write("  → PASS(g)\n")
                f.write("▶ growing:g8b_design_verifier_clean_pass (work=/tmp/drill-g8b-bbbb)\n")

            ps_lines = [
                "1001 zsh 00:58 /usr/bin/zsh -c bash ~/.claude/loops/drill/run.sh > %s 2>&1" % log_path,
                "1002 bash 00:57 bash /home/u/.claude/loops/drill/run.sh",
            ]

            with mock.patch("fleet.collectors.procscan._ps_lines", return_value=ps_lines), \
                 mock.patch("fleet.collectors.dispatch.os.readlink",
                            return_value="/home/u/agent_setting"), \
                 mock.patch("fleet.collectors.procscan.read_environ", return_value={
                     "CLAUDE_CODE_SESSION_ID": "parent-sid",
                     "CLAUDE_CODE_CHILD_SESSION": "1",
                     "CLAUDECODE": "1",
                     "PWD": "/home/u/agent_setting",
                 }):
                jobs = dispatch._scan_processes()

        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job.key, "drill")
        self.assertEqual(job.slug, "g8b_design_verifier_clean_pass")
        self.assertEqual(job.mode, "loop/drill")
        self.assertEqual(job.stage, "running")
        self.assertEqual(job.cwd, "/home/u/agent_setting")
        self.assertEqual(job.parent_sid, "parent-sid")
        self.assertEqual(job.parent_cwd, "/home/u/agent_setting")
        self.assertTrue(job.is_child)
        self.assertEqual(job.harness, "claude")
        self.assertEqual(job.worker_role, "g8b_design_verifier_clean_pass")

    def test_proc_scan_finds_the_parent_session_of_every_harness(self):
        def scan(ps_line, env):
            with mock.patch("fleet.collectors.procscan._ps_lines", return_value=[ps_line]), \
                 mock.patch("fleet.collectors.dispatch.os.readlink", return_value="/tmp/unit-wt"), \
                 mock.patch("fleet.collectors.procscan.read_environ", return_value=env), \
                 mock.patch("fleet.collectors.procscan.read_proc_start", return_value="11"), \
                 mock.patch.object(dispatch, "_claude_job_model", return_value="claude-test"):
                jobs = dispatch._scan_processes()
            self.assertEqual(len(jobs), 1)
            return jobs[0]

        lines = {
            "dispatch": "123 claude 00:08 claude -p /autopilot-code --mode dev",
            "loop": "1002 bash 00:57 bash /home/u/.claude/loops/study.sh",
        }
        parents = {
            "claude": {"CLAUDE_CODE_SESSION_ID": "claude-parent"},
            "codex": {"CODEX_THREAD_ID": "codex-parent", "CODEX_HOME": "/nonexistent/codex-home"},
            "opencode": {"OPENCODE_SESSION_ID": "opencode-parent"},
        }
        for kind, line in lines.items():
            for harness, env in parents.items():
                with self.subTest(kind=kind, harness=harness):
                    job = scan(line, env)
                    self.assertEqual(job.parent_sid, harness + "-parent")
                    self.assertTrue(job.is_child)
            with self.subTest(kind=kind, harness="registered parent wins"):
                job = scan(line, {"AGENT_DISPATCH_PARENT_SESSION_ID": "registered-parent",
                                  "CODEX_THREAD_ID": "inherited-thread",
                                  "CODEX_HOME": "/nonexistent/codex-home"})
                self.assertEqual(job.parent_sid, "registered-parent")
            with self.subTest(kind=kind, harness="none"):
                job = scan(line, {})
                self.assertIsNone(job.parent_sid)
                self.assertFalse(job.is_child)

    def test_collect_reads_current_and_legacy_jobs_logs_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            current = os.path.join(tmp, "current.jobs.log")
            legacy = os.path.join(tmp, "legacy.jobs.log")
            current_wt = os.path.join(tmp, "current-wt")
            legacy_wt = os.path.join(tmp, "legacy-wt")
            os.makedirs(current_wt, exist_ok=True)
            os.makedirs(legacy_wt, exist_ok=True)
            with open(current, "w") as f:
                f.write("\t".join([
                    "2026-07-05T01:00:00+00:00", "open", "repo", current_wt,
                    "current-codex-job",
                    "capability=autopilot-code,mode=dev,qa=standard,harness=codex",
                ]) + "\n")
            with open(legacy, "w") as f:
                f.write("\t".join([
                    "2026-07-05T01:00:01+00:00", "open", "repo", legacy_wt,
                    "legacy-claude-drill",
                    "capability=drill,mode=loop/drill,qa=quick,harness=claude",
                ]) + "\n")

            with mock.patch.object(dispatch, "_candidate_jobs_paths",
                                   return_value=[current, legacy]), \
                 mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
                 mock.patch.object(dispatch, "_dispatch_liveness",
                                   side_effect=lambda *a, **k: "working"):
                jobs = dispatch.collect()

            self.assertEqual({j.slug for j in jobs}, {
                "current-codex-job",
                "legacy-claude-drill",
            })
            self.assertEqual(dispatch.collect.last_malformed, 0)

    def test_collect_enriches_tokenless_log_job(self):
        """Case 1 — collect() end-to-end: a harness=None jobs.log row whose worktree
        matches a live (mocked) claude -p cwd gets harness/pid/model backfilled."""
        with tempfile.TemporaryDirectory() as tmp:
            worktree = os.path.join(tmp, "worktree")
            os.makedirs(worktree, exist_ok=True)
            jobs_log = os.path.join(tmp, "jobs.log")
            row = "\t".join([
                "2026-07-05T01:00:00+00:00", "open", "testrepo", worktree,
                "test-slug", "capability=autopilot-code,mode=dev,qa=quick",
            ])
            with open(jobs_log, "w") as f:
                f.write(row + "\n")

            # Key normalized with the SAME helper collect()'s lookup uses, so the tempdir
            # path matches even if realpath rewrites it (plan D3 note).
            norm_key = dispatch._norm_cwd(worktree)

            with mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
                 mock.patch.object(dispatch, "_live_claude_cwds",
                                    return_value={norm_key: 4242}), \
                 mock.patch.object(dispatch, "_claude_job_model", return_value="Opus 4.8"), \
                 mock.patch.object(dispatch, "_job_liveness",
                                    side_effect=lambda *a, **k: "working"):
                # live_stage() is intentionally left unmocked — it only walks the tmp
                # worktree (no plans/ dir there → falls back to the raw status), which
                # stays hermetic (plan D3 note).
                jobs = dispatch.collect(jobs_path=jobs_log)

            self.assertEqual(len(jobs), 1)
            job = jobs[0]
            self.assertEqual(job.harness, "claude")
            self.assertEqual(job.pid, 4242)
            self.assertEqual(job.model, "Opus 4.8")

    def test_collect_backfills_attempt_log_for_proc_job_summary_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree = os.path.join(tmp, "worktree")
            artifact = os.path.join(tmp, "artifacts")
            log_dir = os.path.join(artifact, "plans", "task", "_internal", "stage_logs")
            os.makedirs(worktree)
            os.makedirs(log_dir)
            attempt = "att-proc-summary"
            log_file = os.path.join(log_dir, "proc-slug.%s.codex.jsonl" % attempt)
            with open(log_file, "w", encoding="utf-8") as stream:
                stream.write('{"type":"item.completed","item":{"type":"agent_message",'
                             '"text":"working"}}\n')
            jobs_log = os.path.join(tmp, "jobs.log")
            with open(jobs_log, "w", encoding="utf-8") as stream:
                stream.write(
                    "2026-07-05T01:00:00+00:00\topen\trepo\t%s\tproc-slug\t"
                    "capability=autopilot-code,capability_mode=debug,worker_mode=qa/test,"
                    "mode=debug,profile=light,harness=codex,attempt_id=%s,"
                    "artifact_root=%s,log_file=%s\n"
                    % (worktree, attempt, artifact, log_file)
                )
            proc_job = dispatch.DispatchJob(
                key="code", slug="proc-slug", cwd=worktree, pid=4242,
                harness="codex", source="proc", is_child=True, attempt_id=attempt,
                mode="debug", capability_mode="debug", worker_mode="qa/test",
                profile="light",
            )
            with mock.patch.object(dispatch, "_scan_processes", return_value=[proc_job]), \
                 mock.patch.object(dispatch, "_dispatch_liveness", return_value="working"):
                jobs = dispatch.collect(jobs_path=jobs_log)
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]._transcript_path, os.path.realpath(log_file))
            self.assertEqual(jobs[0]._summary_sid, "dispatch-" + attempt)
            self.assertEqual(jobs[0].artifact_root, artifact)

    def test_collect_backfills_owner_route_by_exact_attempt_across_same_slug_retry(self):
        # F-97e (2026-09-02): identity is attempt-scoped, not slug-scoped, so two rows
        # sharing a slug under different attempt ids are now two distinct jobs — this is
        # the exact fix that lets a dispatch-depth-1 owner survive a same-slug depth-2
        # child instead of being clobbered by "latest row per slug" reconciliation. The
        # live proc's own attempt (attempt_a) must still resolve its EXACT route/artifact
        # metadata via attempt-indexed backfill, unaffected by the other row's presence.
        with tempfile.TemporaryDirectory() as tmp:
            worktree = os.path.join(tmp, "worktree")
            artifact_a = os.path.join(tmp, "artifacts-a")
            artifact_b = os.path.join(tmp, "artifacts-b")
            os.makedirs(worktree)
            attempt_a = "att-owner-a"
            attempt_b = "att-owner-b"
            route_a = os.path.join(artifact_a, "owner-a.route.json")
            route_b = os.path.join(artifact_b, "owner-b.route.json")
            jobs_log = os.path.join(tmp, "jobs.log")

            def row(attempt, artifact, route, timestamp):
                return "\t".join([
                    timestamp, "open", "repo", worktree, "same-slug-owner",
                    "capability=autopilot-code,capability_mode=debug,worker_mode=dev/backend,"
                    "mode=debug,profile=light,harness=codex,worker_type=owner,depth=1,"
                    "attempt_id=%s,artifact_root=%s,owner_route_file=%s,"
                    "owner_route_id=rt-%s,owner_route_hash=hash-%s,log_file=%s"
                    % (attempt, artifact, route, attempt[-1], attempt[-1],
                       os.path.join(artifact, "attempt.jsonl")),
                ]) + "\n"

            with open(jobs_log, "w", encoding="utf-8") as stream:
                stream.write(row(attempt_a, artifact_a, route_a,
                                 "2026-07-05T01:00:00+00:00"))
                stream.write(row(attempt_b, artifact_b, route_b,
                                 "2026-07-05T02:00:00+00:00"))

            proc_job = DispatchJob(
                key="code", slug="same-slug-owner", cwd=worktree, pid=4242,
                harness="codex", source="proc", is_child=True, attempt_id=attempt_a,
                mode="debug", capability_mode="debug", worker_mode="dev/backend",
                profile="light", worker_type="owner", depth=1, dispatch_depth=1,
            )
            with mock.patch.object(dispatch, "_scan_processes", return_value=[proc_job]), \
                 mock.patch.object(dispatch, "_dispatch_liveness", return_value="working"):
                jobs = dispatch.collect(jobs_path=jobs_log)

            self.assertEqual(len(jobs), 2)
            by_attempt = {j.attempt_id: j for j in jobs}
            job = by_attempt[attempt_a]
            self.assertEqual(job.owner_route_file, route_a)
            self.assertEqual(job.owner_route_id, "rt-a")
            self.assertEqual(job.owner_route_hash, "hash-a")
            self.assertEqual(job.artifact_root, artifact_a)
            self.assertEqual(job._log_file, os.path.join(artifact_a, "attempt.jsonl"))
            self.assertIn(attempt_b, by_attempt)

    def test_argv_matched_pid_excluded_from_cwd_scan(self):
        """Case 2 — an already argv-matched (proc-scanned) pid is passed into
        _live_claude_cwds's exclude_pids, so it is never re-resolved via cwd. A distinct
        tokenless open row is present so the candidate guard in collect() actually runs the
        cwd scan (an all-argv-matched collect legitimately skips the second `ps`)."""
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            worktree = os.path.join(tmp, "wt")
            with open(jobs_log, "w") as f:
                f.write("2026-07-05T01:00:00+09:00\topen\trepo\t%s\ttokenless-slug\t"
                        "capability=autopilot-code,mode=dev,qa=standard\n" % worktree)

            proc_job = dispatch.DispatchJob(
                key="code", slug="proc-slug", cwd=tmp, pid=4242, harness="claude",
            )
            with mock.patch.object(dispatch, "_scan_processes", return_value=[proc_job]), \
                 mock.patch.object(dispatch, "_live_claude_cwds",
                                    return_value={}) as m_live, \
                 mock.patch.object(dispatch, "_job_liveness",
                                    side_effect=lambda *a, **k: "working"):
                dispatch.collect(jobs_path=jobs_log)

            m_live.assert_called_once()
            self.assertEqual(m_live.call_args.args[0], {4242})

    def test_no_cwd_scan_when_no_tokenless_candidate(self):
        """Guard — when every job is already argv-matched (no log job with harness=None+cwd),
        collect() skips the extra `ps` spawn: _live_claude_cwds is never called."""
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            open(jobs_log, "w").close()  # empty log → no candidate log jobs
            proc_job = dispatch.DispatchJob(
                key="code", slug="proc-slug", cwd=tmp, pid=4242, harness="claude",
            )
            with mock.patch.object(dispatch, "_scan_processes", return_value=[proc_job]), \
                 mock.patch.object(dispatch, "_live_claude_cwds",
                                    return_value={}) as m_live, \
                 mock.patch.object(dispatch, "_job_liveness",
                                    side_effect=lambda *a, **k: "working"):
                dispatch.collect(jobs_path=jobs_log)
            m_live.assert_not_called()

    def test_p_token_gate_and_exclude_filtering(self):
        """Case 3 (helper-level) — _live_claude_cwds keeps only non-excluded exact `-p`
        token rows, rejecting an interactive `claude --resume` row. procscan._ps_lines
        carries no cwd column (pid comm etime args only — procscan.py:53), so cwd is
        ALWAYS resolved via os.readlink("/proc/<pid>/cwd"); that seam is mocked here too
        (mapping each synthetic pid to a distinct tmp cwd) so this case touches NO real
        /proc or sessions path — without it the helper would hit the real /proc/<pid>/cwd,
        get OSError, fall back to the real ~/.claude/sessions/<pid>.json, get None, and
        skip the pid entirely (returned dict {}), which would make this assertion
        unprovable (plan D3 round-2 fix)."""
        ps_lines = [
            "1001 claude 00:10 claude -p --model opus",   # -p token, EXCLUDED pid
            "1002 claude 00:05 claude -p --model opus",   # -p token, kept
            "1003 claude 00:20 claude --resume",          # interactive — no -p token
        ]
        cwd_by_proc_path = {
            "/proc/1001/cwd": "/tmp/fleet-test-cwd-1001",
            "/proc/1002/cwd": "/tmp/fleet-test-cwd-1002",
            "/proc/1003/cwd": "/tmp/fleet-test-cwd-1003",
        }

        def fake_readlink(path):
            if path in cwd_by_proc_path:
                return cwd_by_proc_path[path]
            raise OSError(2, "No such file or directory", path)

        with mock.patch("fleet.collectors.procscan._ps_lines", return_value=ps_lines), \
             mock.patch("fleet.collectors.dispatch.os.readlink", side_effect=fake_readlink):
            result = dispatch._live_claude_cwds({1001})

        expected_key = dispatch._norm_cwd("/tmp/fleet-test-cwd-1002")
        self.assertEqual(result, {expected_key: 1002})


# --- D4: _job_liveness profile-path assembly (string check, no real filesystem) ---
class JobLivenessPathAssemblyTest(unittest.TestCase):

    def test_registered_worker_home_wins_over_legacy_profile_and_main_store(self):
        job = type('Job', (), {'_registry_metadata': {'runtime_home': '/WORKER'}})()
        self.assertEqual(dispatch._codex_sessions_dir('legacy', 'job', job=job), '/WORKER/sessions')
        self.assertEqual(dispatch._codex_sessions_dirs('/cwd', 'legacy', 'job', job=job), ['/WORKER/sessions'])
        calls = []
        def no_store(path):
            calls.append(path)
            raise OSError
        with mock.patch('fleet.collectors.dispatch.os.listdir', side_effect=no_store), \
             mock.patch('fleet.collectors.dispatch._native_home_admitted', return_value=True):
            dispatch._job_liveness('/cwd', 0, profile='legacy', slug='job', job=job)
        self.assertEqual(calls, [os.path.join('/WORKER', 'projects', dispatch._enc('/cwd'))])

    def test_opencode_registered_worker_uses_its_own_database(self):
        job = type('Job', (), {'_registry_metadata': {'opencode_runtime_dir': '/WORKER/runtime'}})()
        with mock.patch('fleet.collectors.dispatch.os.path.exists', return_value=False) as exists:
            self.assertEqual(dispatch._opencode_job_liveness('/cwd', 0, job=job), 'unknown')
        exists.assert_called_once_with('/WORKER/runtime/data/opencode/opencode.db')

    def test_profile_branch_composes_under_registry_home(self):
        calls = []

        def fake_listdir(path):
            calls.append(path)
            raise OSError

        with mock.patch.object(dispatch, "_registry_home", return_value="/REGISTRY"), \
             mock.patch.object(dispatch, "_proj_home", return_value="/RUNTIME"), \
             mock.patch("fleet.collectors.dispatch.os.listdir", side_effect=fake_listdir):
            result = dispatch._job_liveness("/some/jcwd", now=0, profile="lab-runner",
                                             slug="my-slug")

        expected = os.path.join("/REGISTRY", ".dispatch", "homes", "my-slug.lab-runner",
                                 "projects", dispatch._enc("/some/jcwd"))
        self.assertEqual(calls, [expected])
        self.assertEqual(result, "dead")

    def test_non_profile_branch_composes_under_proj_home(self):
        calls = []

        def fake_listdir(path):
            calls.append(path)
            raise OSError

        with mock.patch.object(dispatch, "_registry_home", return_value="/REGISTRY"), \
             mock.patch.object(dispatch, "_proj_home", return_value="/RUNTIME"), \
             mock.patch("fleet.collectors.dispatch.os.listdir", side_effect=fake_listdir):
            result = dispatch._job_liveness("/some/jcwd", now=0, profile=None, slug=None)

        expected = os.path.join("/RUNTIME", "projects", dispatch._enc("/some/jcwd"))
        self.assertEqual(calls, [expected])
        self.assertEqual(result, "dead")


class CodexJobLivenessPathTest(unittest.TestCase):

    def _rollout(self, sessions, name, cwd=None, mtime=1000.0, malformed=False):
        directory = os.path.join(sessions, "2033", "05", "18")
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "rollout-%s.jsonl" % name)
        with open(path, "w", encoding="utf-8") as handle:
            if malformed:
                handle.write("{not-json\n")
            else:
                handle.write(json.dumps({"payload": {"cwd": cwd}}) + "\n")
        os.utime(path, (mtime, mtime))
        return path

    def test_nested_worker_uses_worktree_local_codex_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree = os.path.join(tmp, "nested-worktree")
            sessions = os.path.join(
                worktree, ".dispatch", "codex-home", "sessions", "2026", "07", "13"
            )
            os.makedirs(sessions)
            rollout = os.path.join(sessions, "rollout-test.jsonl")
            with open(rollout, "w", encoding="utf-8") as f:
                f.write(json.dumps({"payload": {"cwd": worktree}}) + "\n")

            now = os.path.getmtime(rollout)
            with mock.patch.object(
                dispatch, "_codex_home", return_value=os.path.join(tmp, "missing")
            ):
                result = dispatch._codex_job_liveness(
                    worktree, now=now, profile=None, slug="nested-child"
                )

        self.assertEqual(result, "working")

    def test_profile_job_does_not_fall_back_to_worktree_local_home(self):
        with mock.patch.object(dispatch, "_registry_home", return_value="/REGISTRY"):
            result = dispatch._codex_sessions_dirs(
                "/worktree", profile="lab", slug="nested-child"
            )

        self.assertEqual(result, [
            "/REGISTRY/.dispatch/homes/nested-child.lab/sessions"
        ])

    def test_shared_default_root_is_walked_once_and_each_rollout_parsed_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "sessions")
            self._rollout(root, "one", "/work/a")
            self._rollout(root, "two", "/work/b")
            jobs = [
                DispatchJob(
                    key="code", slug="job-%d" % index, cwd="/work/a",
                    harness="codex",
                )
                for index in range(3)
            ]
            walked = list(os.walk(root))
            with mock.patch.object(
                dispatch, "_codex_sessions_dirs", return_value=[root, root]
            ), mock.patch.object(
                dispatch, "_codex_transcript_cwd",
                wraps=dispatch._codex_transcript_cwd,
            ) as parse, mock.patch.object(
                dispatch.os, "walk", return_value=iter(walked)
            ) as walk:
                index = dispatch._build_codex_rollout_index(jobs)
            self.assertEqual(walk.call_count, 1)
            self.assertEqual(parse.call_count, 2)
            self.assertEqual(index[os.path.abspath(root)]["/work/a"], 1000.0)

    def test_nested_and_default_roots_choose_newest_matching_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            nested = os.path.join(tmp, "nested", "sessions")
            default = os.path.join(tmp, "default", "sessions")
            self._rollout(nested, "nested", "/work/a", 1200.0)
            self._rollout(default, "default", "/work/a", 1100.0)
            job = DispatchJob(
                key="code", slug="nested", cwd="/work/a", harness="codex"
            )
            with mock.patch.object(
                dispatch, "_codex_sessions_dirs", return_value=[nested, default]
            ):
                index = dispatch._build_codex_rollout_index([job])
                state = dispatch._codex_job_liveness(
                    "/work/a", now=1250.0, codex_index=index
                )
            self.assertEqual(state, "working")
            self.assertEqual(index[os.path.abspath(nested)]["/work/a"], 1200.0)
            self.assertEqual(index[os.path.abspath(default)]["/work/a"], 1100.0)

    def test_two_profile_homes_with_same_cwd_remain_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root_a = os.path.join(
                tmp, ".dispatch", "homes", "alpha.lab", "sessions"
            )
            root_b = os.path.join(
                tmp, ".dispatch", "homes", "beta.lab", "sessions"
            )
            self._rollout(root_a, "alpha", "/work/shared", 990.0)
            self._rollout(root_b, "beta", "/work/shared", 1.0)
            alpha = DispatchJob(
                key="code", slug="alpha", cwd="/work/shared",
                harness="codex", profile="lab",
            )
            beta = DispatchJob(
                key="code", slug="beta", cwd="/work/shared",
                harness="codex", profile="lab",
            )
            with mock.patch.object(dispatch, "_registry_home", return_value=tmp):
                index = dispatch._build_codex_rollout_index([alpha, beta])
                alpha_state = dispatch._codex_job_liveness(
                    alpha.cwd, now=1000.0, profile=alpha.profile,
                    slug=alpha.slug, codex_index=index,
                )
                beta_state = dispatch._codex_job_liveness(
                    beta.cwd, now=1000.0, profile=beta.profile,
                    slug=beta.slug, codex_index=index,
                )
            self.assertEqual(alpha_state, "working")
            self.assertEqual(beta_state, "stale")

    def test_duplicate_physical_rollout_is_parsed_once_but_scoped_to_both_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root_a = os.path.join(tmp, "a")
            root_b = os.path.join(tmp, "b")
            original = self._rollout(root_a, "physical", "/work/shared", 900.0)
            linked_dir = os.path.join(root_b, "2033", "05", "18")
            os.makedirs(linked_dir)
            linked = os.path.join(linked_dir, "rollout-linked.jsonl")
            os.symlink(original, linked)
            jobs = [
                DispatchJob(key="code", slug="a", cwd="/work/shared", harness="codex"),
                DispatchJob(key="code", slug="b", cwd="/work/shared", harness="codex"),
            ]

            def roots(_cwd, _profile=None, slug=None):
                return [root_a] if slug == "a" else [root_b]

            with mock.patch.object(
                dispatch, "_codex_sessions_dirs", side_effect=roots
            ), mock.patch.object(
                dispatch, "_codex_transcript_cwd",
                wraps=dispatch._codex_transcript_cwd,
            ) as parse:
                index = dispatch._build_codex_rollout_index(jobs)
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(index[os.path.abspath(root_a)]["/work/shared"], 900.0)
            self.assertEqual(index[os.path.abspath(root_b)]["/work/shared"], 900.0)

    def test_malformed_absent_cwd_and_vanished_files_are_omitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "sessions")
            self._rollout(root, "malformed", malformed=True)
            self._rollout(root, "absent", cwd=None)
            vanished = self._rollout(root, "vanished", cwd="/work/a")
            job = DispatchJob(
                key="code", slug="job", cwd="/work/a", harness="codex"
            )
            original = dispatch._codex_transcript_cwd

            def parse(path):
                result = original(path)
                if path == vanished:
                    os.unlink(path)
                return result

            with mock.patch.object(
                dispatch, "_codex_sessions_dirs", return_value=[root]
            ), mock.patch.object(
                dispatch, "_codex_transcript_cwd", side_effect=parse
            ):
                index = dispatch._build_codex_rollout_index([job])
            self.assertEqual(index[os.path.abspath(root)], {})
            self.assertEqual(
                dispatch._codex_job_liveness(
                    "/work/a", now=1000.0, codex_index=index
                ),
                "dead",
            )
            self.assertEqual(
                dispatch._codex_job_liveness(
                    None, now=1000.0, codex_index=index
                ),
                "unknown",
            )

    def test_unreadable_root_is_contained_as_empty_index(self):
        job = DispatchJob(
            key="code", slug="job", cwd="/work/a", harness="codex"
        )
        root = "/unreadable/sessions"
        with mock.patch.object(
            dispatch, "_codex_sessions_dirs", return_value=[root]
        ), mock.patch.object(dispatch.os, "walk", side_effect=OSError):
            index = dispatch._build_codex_rollout_index([job])
        self.assertEqual(index, {os.path.abspath(root): {}})

    def test_indexed_and_legacy_classifier_evidence_are_equal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "sessions")
            self._rollout(root, "active", "/work/a", 990.0)
            legacy = DispatchJob(
                key="code", slug="legacy", cwd="/work/a",
                source="jobs", status="open", harness="codex",
            )
            indexed = DispatchJob(
                key="code", slug="legacy", cwd="/work/a",
                source="jobs", status="open", harness="codex",
            )
            with mock.patch.object(
                dispatch, "_codex_sessions_dirs", return_value=[root]
            ):
                index = dispatch._build_codex_rollout_index([indexed])
                legacy_state = dispatch._dispatch_liveness(
                    legacy, now=1000.0, track=False, codex_index=None
                )
                indexed_state = dispatch._dispatch_liveness(
                    indexed, now=1000.0, track=False, codex_index=index
                )
            self.assertEqual(indexed_state, legacy_state)
            self.assertEqual(indexed.state_evidence, legacy.state_evidence)

    def test_collect_shares_one_exact_index_through_reconcile_and_final_loop(self):
        job = DispatchJob(
            key="code", slug="job", cwd="/work/a",
            source="proc", harness="codex",
        )
        sentinel = {"/root": {"/work/a": 1000.0}}
        with mock.patch.object(dispatch, "_scan_processes", return_value=[job]), \
             mock.patch.object(dispatch, "_candidate_jobs_paths", return_value=[]), \
             mock.patch.object(
                 dispatch, "_build_codex_rollout_index", return_value=sentinel
             ), \
             mock.patch.object(
                 dispatch, "_reconcile_drill_rows", return_value=[job]
             ) as reconcile, \
             mock.patch.object(
                 dispatch, "_dispatch_liveness", return_value="working"
             ) as classify:
            rows = dispatch.collect()
        self.assertEqual(rows, [job])
        self.assertIs(reconcile.call_args.kwargs["codex_index"], sentinel)
        self.assertIs(classify.call_args.kwargs["codex_index"], sentinel)

    def test_collect_builder_failure_preserves_rows_with_legacy_fallback(self):
        job = DispatchJob(
            key="code", slug="job", cwd="/work/a",
            source="proc", harness="codex",
        )
        with mock.patch.object(dispatch, "_scan_processes", return_value=[job]), \
             mock.patch.object(dispatch, "_candidate_jobs_paths", return_value=[]), \
             mock.patch.object(
                 dispatch, "_build_codex_rollout_index",
                 side_effect=RuntimeError("builder failed"),
             ), \
             mock.patch.object(
                 dispatch, "_reconcile_drill_rows", return_value=[job]
             ) as reconcile, \
             mock.patch.object(
                 dispatch, "_dispatch_liveness", return_value="working"
             ) as classify:
            rows = dispatch.collect()
        self.assertEqual(rows, [job])
        self.assertIsNone(reconcile.call_args.kwargs["codex_index"])
        self.assertIsNone(classify.call_args.kwargs["codex_index"])


class CodexAttemptIdentityTest(unittest.TestCase):
    """Exact registry identity outranks another retry's cwd-wide rollout mtime."""

    def test_scan_preserves_pid_start_and_attempt_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            with open(jobs_log, "w", encoding="utf-8") as f:
                f.write(
                    "2026-07-16T00:00:00+00:00\topen\trepo\t%s\tretry-r5\t"
                    "capability=autopilot-code,harness=codex,depth=2,"
                    "route_id=rt-a,route_node=test,pid=4242,pid_start=777,pid_scope=namespace-local,"
                    "pid_host=5252,pid_host_start=888,pid_host_ns=pid:[outer],"
                    "pid_ns=pid:[inner],pid_observer_ns=pid:[inner],"
                    "pid_host_proof=nspid-procfs-root-v1,pgid=4242,"
                    "attempt_id=att-0123456789abcdef\n" % tmp
                )
            rows, malformed = dispatch._scan_jobs_log(jobs_log, set())

        self.assertEqual(malformed, 0)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].pid)
        self.assertIsNone(rows[0].proc_start)
        self.assertEqual(rows[0].pid_scope, "namespace-local")
        self.assertEqual(rows[0].pid_local, 4242)
        self.assertEqual(rows[0].pid_local_start, "777")
        self.assertEqual(rows[0].pid_host, 5252)
        self.assertEqual(rows[0].pid_host_start, "888")
        self.assertEqual(rows[0].pid_host_ns, "pid:[outer]")
        self.assertEqual(rows[0].pid_ns, "pid:[inner]")
        self.assertEqual(rows[0].pid_observer_ns, "pid:[inner]")
        self.assertEqual(rows[0].pid_host_proof, "nspid-procfs-root-v1")
        self.assertEqual(rows[0].pgid, 4242)
        self.assertIsNone(rows[0].pid_identity_source)
        self.assertEqual(rows[0].attempt_id, "att-0123456789abcdef")
        self.assertEqual(rows[0].registry_order, 0)
        payload = rows[0].to_dict()
        self.assertEqual(
            {key: payload[key] for key in (
                "pid", "pid_local", "pid_local_start", "pid_host",
                "pid_host_start", "pid_host_ns", "pid_ns",
                "pid_observer_ns", "pid_host_proof", "pgid",
                "pid_identity_source",
            )},
            {
                "pid": None, "pid_local": 4242, "pid_local_start": "777",
                "pid_host": 5252, "pid_host_start": "888",
                "pid_host_ns": "pid:[outer]", "pid_ns": "pid:[inner]",
                "pid_observer_ns": "pid:[inner]",
                "pid_host_proof": "nspid-procfs-root-v1", "pgid": 4242,
                "pid_identity_source": None,
            },
        )

    def test_exited_retries_cannot_share_fresh_rollout_liveness(self):
        jobs = [
            DispatchJob(key="code-test", slug="test-r%d" % retry, cwd="/work/wt",
                        source="jobs", status="open", harness="codex", depth=2,
                        route_id="rt-a", route_node="test", pid=4200 + retry,
                        proc_start=str(700 + retry),
                        attempt_id="att-%016x" % retry)
            for retry in range(2, 6)
        ]
        with mock.patch.object(dispatch, "_job_transcript_signal", return_value="working"), \
             mock.patch("fleet.collectors.dispatch.os.path.exists", return_value=False):
            states = [dispatch._dispatch_liveness(job, now=1000.0, track=False) for job in jobs]

        self.assertEqual(states, ["dead"] * 4)
        self.assertTrue(all(job.state_evidence["tier"] == 2 for job in jobs))

    def test_matching_attempt_identity_beats_stale_rollout(self):
        job = DispatchJob(key="code-test", slug="test-r5", cwd="/work/wt",
                          source="jobs", status="open", harness="codex", pid=4242,
                          proc_start="777", attempt_id="att-0123456789abcdef")
        with mock.patch.object(dispatch, "_job_transcript_signal", return_value="stale"), \
             mock.patch("fleet.collectors.dispatch.os.path.exists", return_value=True), \
             mock.patch.object(dispatch.procscan, "read_proc_start", return_value="777"):
            state = dispatch._dispatch_liveness(job, now=1000.0, track=False)

        self.assertEqual(state, "working")
        self.assertEqual(job.state_evidence["tier"], 2)
        self.assertEqual(job.state_evidence["classifier_source"], ATTEMPT_CLASSIFIER_SOURCE)
        self.assertEqual(job.state_evidence["attempt"]["attempt_id"], "att-0123456789abcdef")

    def test_attempt_heartbeat_is_exposed_through_the_same_classifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat_dir=os.path.join(tmp,".dispatch","heartbeats");os.makedirs(heartbeat_dir)
            attempt="att-heartbeat00001"
            with open(os.path.join(heartbeat_dir,attempt+".json"),"w",encoding="utf-8") as out:
                json.dump({"phase":"test","sequence":4,"evidence_digest":"d","updated_at":900},out)
            job=DispatchJob(key="code-test",slug="heartbeat",cwd="/work/wt",source="jobs",
                            status="open",harness="codex",pid=4242,proc_start="777",
                            attempt_id=attempt,route_id="rt-a",route_node="test")
            with mock.patch.object(dispatch,"_registry_home",return_value=tmp),\
                 mock.patch.object(dispatch,"_job_transcript_signal",return_value="stale"),\
                 mock.patch("fleet.collectors.dispatch.os.path.exists",return_value=True),\
                 mock.patch.object(dispatch.procscan,"read_proc_start",return_value="777"):
                state=dispatch._dispatch_liveness(job,now=1000.0,track=False)
        self.assertEqual(state,"working")
        self.assertEqual(job.state_evidence["classifier_source"],ATTEMPT_CLASSIFIER_SOURCE)
        self.assertEqual(job.state_evidence["attempt"]["heartbeat"]["sequence"],4)
        self.assertTrue(job.state_evidence["attempt"]["progress_fingerprint"])

    def test_namespace_local_pid_uses_exact_fresh_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat_dir = os.path.join(tmp, ".dispatch", "heartbeats")
            os.makedirs(heartbeat_dir)
            attempt = "att-namespace-fresh"
            with open(os.path.join(heartbeat_dir, attempt + ".json"), "w", encoding="utf-8") as out:
                json.dump({"attempt_id": attempt, "route_id": "rt-a", "route_node": "test",
                           "phase": "tool", "sequence": 3, "updated_at": 990}, out)
            job = DispatchJob(key="code-test", slug="namespace", cwd="/work/wt", source="jobs",
                              status="open", harness="codex", pid=437, proc_start="777",
                              pid_scope="namespace-local", attempt_id=attempt,
                              route_id="rt-a", route_node="test")
            with mock.patch.object(dispatch, "_registry_home", return_value=tmp), \
                 mock.patch.object(dispatch, "_job_transcript_signal", return_value="stale"), \
                 mock.patch("fleet.collectors.dispatch.os.path.exists", return_value=False):
                state = dispatch._dispatch_liveness(job, now=1000.0, track=False)

        self.assertEqual(state, "working")
        self.assertEqual(job.state_evidence["attempt"]["source"], "heartbeat")
        self.assertEqual(job.state_evidence["attempt"]["pid_scope"], "namespace-local")

    def test_namespace_heartbeat_uses_row_registry_state_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            launch_home = os.path.join(tmp, "release")
            state_root = os.path.join(tmp, "state")
            heartbeat_dir = os.path.join(state_root, "heartbeats")
            os.makedirs(heartbeat_dir)
            os.makedirs(launch_home)
            attempt = "att-sealed-state-root"
            with open(os.path.join(heartbeat_dir, attempt + ".json"), "w",
                      encoding="utf-8") as out:
                json.dump({"attempt_id": attempt, "route_id": "rt-a",
                           "route_node": "test", "phase": "tool",
                           "sequence": 3, "updated_at": 990}, out)
            job = DispatchJob(key="code-test", slug="sealed", cwd="/work/wt",
                              source="jobs", status="open", harness="codex",
                              pid=437, proc_start="777", pid_scope="namespace-local",
                              attempt_id=attempt, route_id="rt-a", route_node="test")
            job._launch_home = launch_home
            job._registry_path = os.path.join(state_root, "jobs.log")
            with mock.patch.object(dispatch, "_job_transcript_signal", return_value="dead"), \
                 mock.patch("fleet.collectors.dispatch.os.path.exists", return_value=False):
                state = dispatch._dispatch_liveness(job, now=1000.0, track=False)

        self.assertEqual(state, "working")
        self.assertEqual(job.state_evidence["attempt"]["source"], "heartbeat")

    def test_namespace_local_numeric_pid_collision_is_not_process_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = DispatchJob(key="code-execute", slug="namespace-visible", cwd="/work/wt",
                              source="jobs", status="open", harness="codex", pid=437,
                              proc_start="777", pid_scope="namespace-local",
                              attempt_id="att-namespace-visible")
            with mock.patch.object(dispatch, "_registry_home", return_value=tmp), \
                 mock.patch.object(dispatch, "_job_transcript_signal", return_value="stale"), \
                 mock.patch("fleet.collectors.dispatch.os.path.exists", return_value=True), \
                 mock.patch.object(dispatch.procscan, "read_proc_start", return_value="777"):
                state = dispatch._dispatch_liveness(job, now=1000.0, track=False)

        self.assertEqual(state, "unknown")
        self.assertEqual(job.state_evidence["attempt"]["source"], "namespace")
        self.assertFalse(job.state_evidence["attempt"]["pid_authoritative"])
        self.assertIn("no authoritative observer proof", job.state_evidence["attempt"]["rule"])

    def test_namespace_bound_outer_pid_is_authoritative_and_full_evidence_survives(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            pid = os.getpid()
            start = str(dispatch.procscan.read_proc_start(pid))
            namespace = os.readlink("/proc/self/ns/pid")
            with open(jobs_log, "w", encoding="utf-8") as out:
                out.write(
                    "2026-07-16T00:00:00+00:00\topen\trepo\t%s\tbound\t"
                    "capability=autopilot-code,harness=codex,depth=2,"
                    "route_id=rt-a,route_node=test,pid=7,pid_start=42,"
                    "pid_scope=namespace-local,pid_observer_ns=pid:[inner],"
                    "pid_host=%s,pid_host_start=%s,pid_host_ns=%s,"
                    "pid_host_proof=nspid-procfs-root-v1,attempt_id=att-bound\n"
                    % (tmp, pid, start, namespace)
                )
            rows, malformed = dispatch._scan_jobs_log(jobs_log, set())
            self.assertEqual(malformed, 0)
            self.assertEqual((rows[0].pid, rows[0].proc_start), (pid, start))
            self.assertEqual(rows[0].pid_identity_source, "host")
            with mock.patch.object(dispatch, "_registry_home", return_value=tmp), \
                 mock.patch.object(dispatch, "_job_transcript_signal", return_value="stale"):
                state = dispatch._dispatch_liveness(rows[0], now=1000.0, track=False)

        self.assertEqual(state, "working")
        evidence = rows[0].state_evidence["attempt"]
        self.assertTrue(evidence["pid_authoritative"])
        self.assertEqual(evidence["pid_identity_source"], "host")
        self.assertEqual((evidence["pid_local"], evidence["pid_host"]), (7, pid))

    def test_namespace_local_terminal_heartbeat_is_only_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat_dir = os.path.join(tmp, ".dispatch", "heartbeats")
            os.makedirs(heartbeat_dir)
            attempt = "att-namespace-terminal"
            with open(os.path.join(heartbeat_dir, attempt + ".json"), "w", encoding="utf-8") as out:
                json.dump({"attempt_id": attempt, "route_id": "rt-a", "route_node": "test",
                           "phase": "terminal", "sequence": 4, "updated_at": 995}, out)
            job = DispatchJob(key="code-test", slug="namespace", cwd="/work/wt", source="jobs",
                              status="open", harness="codex", pid=437, proc_start="777",
                              pid_scope="namespace-local", attempt_id=attempt,
                              route_id="rt-a", route_node="test")
            with mock.patch.object(dispatch, "_registry_home", return_value=tmp), \
                 mock.patch.object(dispatch, "_job_transcript_signal", return_value="working"), \
                 mock.patch("fleet.collectors.dispatch.os.path.exists", return_value=False):
                state = dispatch._dispatch_liveness(job, now=1000.0, track=False)

        self.assertNotEqual(state, "done")
        self.assertNotIn("terminal heartbeat", job.state_evidence["attempt"]["rule"])

    def test_namespace_local_stale_heartbeat_never_uses_cwd_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat_dir = os.path.join(tmp, ".dispatch", "heartbeats")
            os.makedirs(heartbeat_dir)
            attempt = "att-namespace-stale"
            with open(os.path.join(heartbeat_dir, attempt + ".json"), "w", encoding="utf-8") as out:
                json.dump({"attempt_id": attempt, "route_id": "rt-a", "route_node": "test",
                           "phase": "tool", "sequence": 2, "updated_at": 1}, out)
            job = DispatchJob(key="code-test", slug="namespace", cwd="/work/wt", source="jobs",
                              status="open", harness="codex", pid=437, proc_start="777",
                              pid_scope="namespace-local", attempt_id=attempt,
                              route_id="rt-a", route_node="test")
            with mock.patch.object(dispatch, "_registry_home", return_value=tmp), \
                 mock.patch.object(dispatch, "_job_transcript_signal", return_value="working"), \
                 mock.patch("fleet.collectors.dispatch.os.path.exists", return_value=False):
                state = dispatch._dispatch_liveness(job, now=1000.0, track=False)

        self.assertEqual(state, "unknown")
        self.assertEqual(job.state_evidence["tier"], 2)
        self.assertEqual(job.state_evidence["attempt"]["state"], "unknown")

    def test_namespace_local_process_exit_beats_fresh_unrelated_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat_dir = os.path.join(tmp, ".dispatch", "heartbeats")
            watchdog_dir = os.path.join(tmp, ".dispatch", "watchdog")
            os.makedirs(heartbeat_dir)
            os.makedirs(watchdog_dir)
            attempt = "att-namespace-exited"
            with open(os.path.join(heartbeat_dir, attempt + ".json"), "w", encoding="utf-8") as out:
                json.dump({"attempt_id": attempt, "route_id": "rt-a", "route_node": "test",
                           "phase": "launch", "sequence": 1, "updated_at": 995}, out)
            with open(os.path.join(watchdog_dir, attempt + ".json"), "w", encoding="utf-8") as out:
                json.dump({"terminal_action": "process-exited", "observed_at": 996}, out)
            job = DispatchJob(key="code-test", slug="namespace", cwd="/work/wt",
                              source="jobs", status="open", harness="codex", pid=437,
                              proc_start="777", pid_scope="namespace-local",
                              attempt_id=attempt, route_id="rt-a", route_node="test")
            with mock.patch.object(dispatch, "_registry_home", return_value=tmp), \
                 mock.patch.object(dispatch, "_job_transcript_signal", return_value="working"), \
                 mock.patch("fleet.collectors.dispatch.os.path.exists", return_value=False):
                state = dispatch._dispatch_liveness(job, now=1000.0, track=False)

        self.assertEqual(state, "dead")
        self.assertEqual(job.state_evidence["attempt"]["source"], "terminal-observation")
        self.assertIn("process-exited", job.state_evidence["attempt"]["rule"])

    def test_extinct_namespace_row_is_reconcile_needed_despite_a_launch_seed(self):
        # 5th Codex run: the caller's sandbox namespace vanished with the worker.
        # The shared observer, not the launcher's fresh `phase=launch` seed,
        # decides; the row becomes a visible reconcile obligation.
        import dispatch_contract as contract
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            attempt = "att-namespace-extinct-fleet"
            with open(jobs_log, "w", encoding="utf-8") as out:
                out.write(
                    "2026-10-02T11:11:09Z\topen\t/repo\t/wt\tplan\t"
                    "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
                    "execution_surface=registered-headless,registered_worker=1,"
                    "fallback_hop=same-harness-headless,worker_type=stage,harness=codex,"
                    f"attempt_id={attempt},route_id=rt-ns,route_node=plan,"
                    "launch_lifecycle=foreground-scoped,pgid=464,pid=464,"
                    "pid_ns=pid:[4026534323],pid_observer_ns=pid:[4026534323],"
                    "pid_scope=namespace-local,pid_start=537327887\n")
            rows, malformed = dispatch._scan_jobs_log(jobs_log, set())
            self.assertEqual(malformed, 0)

            def probe(_metadata, *, host_complete=False):
                if host_complete:
                    return contract.ProcessGroupObservation("empty")
                return contract.ProcessGroupObservation(
                    "unverifiable", (), "observer-namespace-mismatch")

            seed = {"attempt_id": attempt, "route_id": "rt-ns", "route_node": "plan",
                    "phase": "launch", "kind": "registry", "sequence": 1, "updated_at": 990.0}
            with patch_split(contract, "namespace_gone", return_value="extinct"), \
                 patch_split(contract, "attempt_tagged_descendants", side_effect=probe), \
                 mock.patch.object(dispatch, "_attempt_heartbeat", return_value=seed), \
                 mock.patch.object(dispatch, "_job_transcript_signal", return_value="working"):
                state = dispatch._dispatch_liveness(rows[0], now=1000.0, track=False)
            self.assertEqual(state, "stale")
            self.assertEqual(rows[0].stage, "reconcile-needed")
            observed = rows[0].state_evidence["attempt"]["observed_liveness"]
            self.assertEqual((observed["state"], observed["process_reason"]),
                             ("reconcile-needed", contract.NAMESPACE_EXTINCT_REASON))

    def test_pid_gone_open_row_is_visible_reconcile_needed_without_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            log_file = os.path.join(tmp, "owner.claude.jsonl")
            with open(log_file, "w", encoding="utf-8") as out:
                out.write(json.dumps({
                    "type": "result",
                    "subtype": "error_during_execution",
                    "is_error": True,
                    "api_error_status": 429,
                    "result": "You've reached your Fable 5 limit",
                }) + "\n")
            with open(jobs_log, "w", encoding="utf-8") as out:
                out.write(
                    "2026-07-24T00:00:00Z\topen\t/repo\t/wt\tstale-owner\t"
                    "capability=autopilot-code,harness=claude,"
                    "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
                    "execution_surface=registered-headless,registered_worker=1,"
                    "fallback_hop=same-harness-headless,worker_type=owner,"
                    "attempt_id=att-stale-owner,route_id=rt-stale,route_node=owner,"
                    f"launch_outcome=reaped-before-publish,log_file={log_file}\n"
                )
            before = Path(jobs_log).read_bytes()
            rows, malformed = dispatch._scan_jobs_log(jobs_log, set())
            self.assertEqual(malformed, 0)
            with mock.patch.object(dispatch, "_job_transcript_signal", return_value="working"):
                state = dispatch._dispatch_liveness(rows[0], now=1000.0, track=False)
            self.assertEqual(state, "stale")
            self.assertEqual(rows[0].stage, "reconcile-needed")
            self.assertEqual(
                rows[0].state_evidence["attempt"]["rule"],
                "terminal-observed/reconcile-needed",
            )
            self.assertEqual(Path(jobs_log).read_bytes(), before)
            render.set_show_all(False)
            lines = build_observed_lines(
                [], rows, section="dispatch", narrow=False, malformed=0, layout="wide"
            )
            text = "\n".join(
                "".join(part for part, _key in line) for line in lines if line
            )
            self.assertIn("stale-owner", text)

    def test_parked_owner_uses_shared_supervisor_liveness_classifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            state_dir = os.path.join(tmp, "supervisor-state")
            os.makedirs(state_dir)
            attempt = "att-parked-owner"
            with open(os.path.join(state_dir, attempt + ".json"), "w", encoding="utf-8") as out:
                json.dump(
                    {
                        "schema_version": 2,
                        "parent_attempt_id": attempt,
                        "delivered_attempt_ids": [],
                        "phase": "parked",
                    },
                    out,
                )
            with open(jobs_log, "w", encoding="utf-8") as out:
                out.write(
                    "2026-08-13T00:00:00Z\topen\t/repo\t/wt\tparked-owner\t"
                    "capability=autopilot-code,harness=codex,"
                    "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
                    "execution_surface=registered-headless,registered_worker=1,"
                    "fallback_hop=same-harness-headless,"
                    "worker_type=owner,attempt_id=att-parked-owner,"
                    "route_id=rt-parked,route_node=owner\n"
                )
            rows, malformed = dispatch._scan_jobs_log(jobs_log, set())
            self.assertEqual(malformed, 0)
            observed = mock.Mock(
                state="parked-supervised",
                reason="supervisor-parked",
                process_state="live",
                process_reason="supervisor-lease-held",
            )
            with mock.patch.object(
                dispatch,
                "observed_supervised_owner_liveness",
                return_value=observed,
            ) as classifier, mock.patch.object(
                dispatch, "_job_transcript_signal", return_value="dead"
            ):
                state = dispatch._dispatch_liveness(rows[0], now=1000.0, track=False)
            self.assertEqual(state, "idle")
            self.assertEqual(rows[0].stage, "parked-supervised")
            self.assertEqual(classifier.call_args.kwargs["supervisor_phase"], "parked")
            with mock.patch.object(dispatch, "observed_supervised_owner_liveness", return_value=observed), \
                 mock.patch.object(dispatch, "_job_transcript_signal", return_value="dead"), \
                 mock.patch.object(dispatch, "read_join_observation", return_value={
                     "state": "attention", "children": [{"attempt_id": "att-child",
                     "reason": "process-unverifiable", "recovery_reason": "namespace-not-extinct"}]}):
                state = dispatch._dispatch_liveness(rows[0], now=1000.0, track=False)
            self.assertEqual(state, "blocked")
            self.assertEqual(rows[0].stage, "supervision-attention")
            self.assertEqual(rows[0].state_evidence["join_observation"]["children"][0]["attempt_id"], "att-child")

    def test_legacy_row_without_process_identity_keeps_rollout_fallback(self):
        job = DispatchJob(key="code-test", slug="legacy", cwd="/work/wt",
                          source="jobs", status="open", harness="codex")
        with mock.patch.object(dispatch, "_job_transcript_signal", return_value="working"):
            state = dispatch._dispatch_liveness(job, now=1000.0, track=False)

        self.assertEqual(state, "working")
        self.assertEqual(job.state_evidence["tier"], 3)

    def test_exact_registered_attempt_without_pid_ignores_cwd_transcript(self):
        job = DispatchJob(key="code-test", slug="registered", cwd="/work/wt",
                          source="jobs", status="open", harness="codex",
                          attempt_id="att-registered-no-pid",
                          route_id="rt-a", route_node="test")
        with mock.patch.object(dispatch, "_job_transcript_signal", return_value="working"):
            state = dispatch._dispatch_liveness(job, now=1000.0, track=False)

        self.assertEqual(state, "unknown")
        self.assertEqual(job.state_evidence["tier"], 2)
        self.assertIn("no process identity", job.state_evidence["rule"])

    def test_latest_retry_owns_route_node_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            with open(jobs_log, "w", encoding="utf-8") as f:
                for retry in range(2, 6):
                    f.write(
                        "2026-07-16T00:0%d:00+00:00\topen\trepo\t%s\ttest-r%d\t"
                        "capability=autopilot-code,harness=codex,"
                        "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
                        "execution_surface=registered-headless,registered_worker=1,"
                        "fallback_hop=same-harness-headless,"
                        "route_id=rt-a,route_node=test,attempt_id=att-%016x\n"
                        % (retry, tmp, retry, retry)
                    )

            evidence = dispatch._scan_route_nodes([jobs_log])

        self.assertEqual(evidence["rt-a"]["test"]["slug"], "test-r5")

    def test_default_render_hides_superseded_dead_retries(self):
        jobs = [
            DispatchJob(key="code-test", slug="test-r%d" % retry, cwd="/work/wt",
                        source="jobs", status="open", harness="codex", depth=2,
                        route_id="rt-a", route_node="test",
                        liveness="working" if retry == 5 else "dead")
            for retry in range(2, 6)
        ]
        render.set_show_all(False)
        lines = build_observed_lines([], jobs, section="dispatch", narrow=False,
                                    malformed=0, layout="wide")
        text = "\n".join("".join(part for part, _key in line) for line in lines if line)
        self.assertIn("test-r5", text)
        for retry in range(2, 5):
            self.assertNotIn("test-r%d" % retry, text)
        self.assertNotIn("dead jobs", text)
        self.assertNotIn("  alert ", text)

    def test_default_render_hides_older_working_attempt(self):
        older = DispatchJob(key="code-test", slug="test-r4", cwd="/work/wt",
                            source="jobs", status="open", harness="codex", depth=2,
                            route_id="rt-a", route_node="test", liveness="working",
                            attempt_id="att-0000000000000004", registry_order=4)
        newest = DispatchJob(key="code-test", slug="test-r5", cwd="/work/wt",
                             source="jobs", status="open", harness="codex", depth=2,
                             route_id="rt-a", route_node="test", liveness="working",
                             attempt_id="att-0000000000000005", registry_order=5)
        render.set_show_all(False)
        lines = build_observed_lines([], [older, newest], section="dispatch", narrow=False,
                                    malformed=0, layout="wide")
        text = "\n".join("".join(part for part, _key in line) for line in lines if line)
        self.assertIn("test-r5", text)
        self.assertNotIn("test-r4", text)

    def test_canonical_registry_attempt_beats_later_legacy_file_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            current = os.path.join(tmp, "current.jobs.log")
            legacy = os.path.join(tmp, "legacy.jobs.log")
            with open(current, "w", encoding="utf-8") as f:
                f.write(
                    "2026-07-16T01:00:00+00:00\topen\trepo\t%s\ttest-current\t"
                    "capability=autopilot-code,harness=codex,route_id=rt-a,"
                    "route_node=test,attempt_id=att-current000001\n" % tmp
                )
            with open(legacy, "w", encoding="utf-8") as f:
                for index in range(20):
                    f.write(
                        "2026-07-15T00:%02d:00+00:00\tdone\trepo\t%s\tlegacy-%d\t"
                        "capability=autopilot-code\n" % (index, tmp, index)
                    )
                f.write(
                    "2026-07-15T02:00:00+00:00\topen\trepo\t%s\ttest-legacy\t"
                    "capability=autopilot-code,harness=codex,route_id=rt-a,"
                    "route_node=test,attempt_id=att-legacy0000001\n" % tmp
                )
            with mock.patch.object(dispatch, "_candidate_jobs_paths", return_value=[current, legacy]), \
                 mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
                 mock.patch.object(dispatch, "_dispatch_liveness", return_value="working"):
                jobs = dispatch.collect()

        visible = render._current_attempt_jobs(jobs)
        self.assertEqual([job.slug for job in visible], ["test-current"])
        self.assertEqual({job.slug: job.registry_priority for job in jobs}, {
            "test-current": 0,
            "test-legacy": 1,
        })

    def test_canonical_terminal_evidence_beats_legacy_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            current = os.path.join(tmp, "current.jobs.log")
            legacy = os.path.join(tmp, "legacy.jobs.log")
            with open(current, "w", encoding="utf-8") as f:
                f.write(
                    "2026-07-16T01:00:00+00:00\tdone\trepo\t-\ttest-current\t"
                    "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
                    "execution_surface=registered-headless,registered_worker=1,"
                    "fallback_hop=same-harness-headless,attempt_id=att-current,"
                    "route_id=rt-a,route_node=test,note=current\n"
                )
            with open(legacy, "w", encoding="utf-8") as f:
                f.write(
                    "2026-07-15T01:00:00+00:00\tkilled\trepo\t-\ttest-legacy\t"
                    "route_id=rt-a,route_node=test,note=legacy\n"
                )

            evidence = dispatch._scan_route_nodes([current, legacy])

        self.assertEqual(evidence["rt-a"]["test"]["slug"], "test-current")
        self.assertEqual(evidence["rt-a"]["test"]["note"], "current")


# --- D5: depth-2 registry metadata ---
@mock.patch.object(render, "_SHOW_ALL", True)
class DepthTwoRegistryMetadataTest(unittest.TestCase):


    def test_parent_sid_groups_drill_temp_job_under_parent_project(self):
        from fleet.model import Session
        sess = Session(harness="codex", pid=1, cwd="/work/agent_setting", session_id="parent-sid",
                       slug="agent_setting", liveness="working")
        job = DispatchJob(key="drill", slug="drill-g9", cwd="/tmp/drill-g9-abcd/repo",
                          parent_sid="parent-sid", is_child=True, harness="codex",
                          mode="loop/drill", qa="quick", qa_source="jobslog",
                          liveness="working", worker_role="g9_cross_harness_depth2_dispatch")
        lines = build_observed_lines([sess], [job], section="both", narrow=False, malformed=0,
                                    layout="wide")
        text = "\n".join("".join(part for part, _key in line) for line in lines if line)

        self.assertIn("agent_setting/", text)
        self.assertIn("loop/drill·g9", text)
        self.assertNotIn("drill:g9", text)

    def test_parent_cwd_fallback_groups_drill_temp_job_without_matching_sid(self):
        from fleet.model import Session
        sess = Session(harness="codex", pid=1, cwd="/work/agent_setting", session_id="runtime-sid",
                       slug="agent_setting", liveness="working")
        job = DispatchJob(key="drill", slug="drill-g9", cwd="/tmp/drill-g9-abcd/repo",
                          parent_sid="stale-sid", parent_cwd="/work/agent_setting", is_child=True,
                          harness="codex", mode="loop/drill", qa="quick", qa_source="jobslog",
                          liveness="working", worker_role="g9_cross_harness_depth2_dispatch")
        lines = build_observed_lines([sess], [job], section="both", narrow=False, malformed=0,
                                    layout="wide")
        text = "\n".join("".join(part for part, _key in line) for line in lines if line)

        self.assertIn("agent_setting/", text)
        self.assertIn("loop/drill·g9", text)
        self.assertNotIn("drill:g9", text)
        self.assertNotIn(" main", text)

    @mock.patch("fleet.model.gitinfo.resolve_gitdir", return_value=(None, None))
    def test_unparented_drill_temp_job_groups_under_fixture(self, _gitdir):
        job = DispatchJob(key="drill", slug="drill-g9", cwd="/tmp/drill-g9-abcd/repo",
                          harness="codex", mode="loop/drill", qa="quick", qa_source="jobslog",
                          liveness="working", worker_role="g9_cross_harness_depth2_dispatch")
        lines = build_observed_lines([], [job], section="both", narrow=False, malformed=0,
                                    layout="wide")
        text = "\n".join("".join(part for part, _key in line) for line in lines if line)

        self.assertIn("drill:g9/", text)
        self.assertNotIn("loops/", text)

    @mock.patch("fleet.model.gitinfo.resolve_gitdir", return_value=(None, None))
    def test_drill_case_code_owner_is_group_root_not_orphan(self, _gitdir):
        # 2026-07-24 (user "orphan으로 잡히고 메인 세션은 연결도 안되고"): a non-LOOPS `code` owner
        # spawned INSIDE a drill fixture carries the harness's sentinel parent
        # (`drill-<h>-parent-session`, unresolvable by design). It must render as the drill:<case>
        # group's standalone root — no `(orphan)` tag, no "orphaned dispatch rows" divider — with
        # its depth-2 stage still nested beneath it.
        owner = DispatchJob(key="code", slug="g10-owner-1", cwd="/tmp/drill-g10-abcd/repo",
                            parent_sid="drill-claude-parent-session", is_child=True, depth=1,
                            harness="claude", mode="dev/refactor", qa="standard",
                            qa_source="jobslog", liveness="working", worker_role="owner")
        child = DispatchJob(key="code-test", slug="g10-test-1", cwd="/tmp/drill-g10-abcd/repo",
                            parent_slug="g10-owner-1", parent_sid="drill-claude-parent-session",
                            is_child=True, depth=2, harness="opencode", mode="qa/test",
                            qa="standard", qa_source="jobslog", liveness="working",
                            worker_role="stage")
        lines = build_observed_lines([], [owner, child], section="both", narrow=False,
                                    malformed=0, layout="wide")
        text = "\n".join("".join(p for p, _k in line) for line in lines if line)
        self.assertIn("drill:g10/", text)                  # grouped under the case
        self.assertNotIn("(orphan)", text)                 # NOT flagged orphan
        self.assertNotIn("orphaned dispatch rows", text)   # no orphan divider
        self.assertIn("g10-test", text)                    # depth-2 stage still shown

    def test_non_drill_group_still_orphans_unresolvable_parent(self):
        # Guard the narrowing: the drill exemption is drill:<case>-only. A real repo job with an
        # unresolvable parent keeps the honest `(orphan)` surface so lost work stays visible.
        job = DispatchJob(key="code", slug="lost-owner", cwd="/work/agent_setting",
                          parent_sid="dead-sid", is_child=True, depth=1, harness="claude",
                          mode="dev/refactor", qa="standard", qa_source="jobslog",
                          liveness="working", worker_role="owner")
        lines = build_observed_lines([], [job], section="both", narrow=False, malformed=0,
                                    layout="wide")
        text = "\n".join("".join(p for p, _k in line) for line in lines if line)
        self.assertIn("(orphan)", text)

    def test_dispatch_child_session_matching_jobs_log_cwd_is_hidden(self):
        from fleet.model import Session
        parent = Session(harness="codex", pid=1, cwd="/work/agent_setting",
                         session_id="parent-sid", slug="agent_setting", liveness="working")
        child_session = Session(harness="codex", pid=2, cwd="/tmp/drill-g9-abcd/repo",
                                session_id="child-sid", slug="repo", liveness="working")
        job = DispatchJob(key="drill", slug="drill-g9", cwd="/tmp/drill-g9-abcd/repo",
                          parent_sid="parent-sid", parent_cwd="/work/agent_setting",
                          is_child=True, harness="codex", mode="loop/drill", qa="quick",
                          qa_source="jobslog", source="jobs", liveness="working",
                          worker_role="g9_cross_harness_depth2_dispatch")

        fleet_collectors._mark_dispatch_child_sessions([parent, child_session], [job])
        self.assertFalse(parent.is_child)
        self.assertTrue(child_session.is_child)

        lines = build_observed_lines([parent, child_session], [job], section="both",
                                    narrow=False, malformed=0, layout="wide")
        text = "\n".join("".join(part for part, _key in line) for line in lines if line)
        self.assertIn("agent_setting/", text)
        self.assertIn("loop/drill·g9", text)
        self.assertNotIn("drill:g9", text)

    def test_dispatch_child_session_marker_does_not_hide_parent_cwd(self):
        from fleet.model import Session
        parent = Session(harness="codex", pid=1, cwd="/work/agent_setting",
                         session_id="parent-sid", slug="agent_setting", liveness="working")
        job = DispatchJob(key="drill", slug="drill-g9", cwd="/work/agent_setting",
                          parent_sid="parent-sid", parent_cwd="/work/agent_setting",
                          is_child=True, harness="codex", mode="loop/drill", qa="quick",
                          qa_source="jobslog", source="jobs", liveness="working")

        fleet_collectors._mark_dispatch_child_sessions([parent], [job])
        self.assertFalse(parent.is_child)

    def test_hand_launched_loop_process_does_not_hide_same_cwd_session(self):
        # A loop script `cd`s to $AGENT_SCAN_ROOT (default $HOME) after its session
        # launches it. The proc loop row is not a harness session, so an unrelated
        # session sitting in that directory must stay a visible root.
        ps_lines = ["1002 bash 00:57 bash /home/u/.claude/loops/oncall.sh"]
        with mock.patch("fleet.collectors.procscan._ps_lines", return_value=ps_lines), \
             mock.patch("fleet.collectors.dispatch.os.readlink", return_value="/home/u"), \
             mock.patch("fleet.collectors.procscan.read_environ", return_value={
                 "CLAUDE_CODE_SESSION_ID": "launch-sid", "CLAUDECODE": "1",
                 "PWD": "/work/proj",
             }):
            jobs = dispatch._scan_processes()
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual((job.source, job.mode, job.harness), ("proc", "loop/oncall", "claude"))
        self.assertEqual((job.parent_sid, job.parent_cwd, job.is_child),
                         ("launch-sid", "/work/proj", True))
        launcher = Session(harness="claude", pid=1, cwd="/work/proj",
                           session_id="launch-sid", slug="proj", liveness="working")
        bystander = Session(harness="claude", pid=2, cwd="/home/u",
                            session_id="other-sid", slug="u", liveness="working")

        fleet_collectors._mark_dispatch_child_sessions([launcher, bystander], jobs)

        self.assertFalse(launcher.is_child)
        self.assertFalse(bystander.is_child)

    def test_existing_marked_child_same_cwd_protects_interactive_roots(self):
        from fleet.model import Session
        root_a = Session(harness="claude", pid=1, cwd="/work/agent_setting",
                         session_id="root-a", slug="agent-setting-a", liveness="working")
        root_b = Session(harness="claude", pid=2, cwd="/work/agent_setting",
                         session_id="root-b", slug="agent-setting-b", liveness="idle")
        worker = Session(harness="claude", pid=3, cwd="/work/agent_setting",
                         session_id="worker", slug="agent-setting-worker", liveness="working",
                         is_child=True)
        job = DispatchJob(key="apply", slug="agent_setting", cwd="/work/agent_setting",
                          parent_sid="worker-parent", is_child=True, harness="claude",
                          mode="presentation", liveness="working")

        fleet_collectors._mark_dispatch_child_sessions([root_a, root_b, worker], [job])

        self.assertFalse(root_a.is_child)
        self.assertFalse(root_b.is_child)
        self.assertTrue(worker.is_child)

    def test_drill_jobs_log_row_is_visible_as_loop_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            worktree = os.path.join(tmp, "drill-g6_worktree_dispatch-abcd", "repo")
            os.makedirs(worktree, exist_ok=True)
            row = "\t".join([
                "2026-07-05T01:00:00+00:00", "open", "repo", worktree,
                "drill-codex-g6_worktree_dispatch-010000-1234",
                "capability=drill,mode=loop/drill,qa=quick,intensity=quick,"
                "depth=1,harness=codex,worker_role=g6_worktree_dispatch,owner=drill",
            ])
            with open(jobs_log, "w") as f:
                f.write(row + "\n")

            with mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
                 mock.patch.object(dispatch, "_live_claude_cwds", return_value={}), \
                 mock.patch.object(dispatch, "_dispatch_liveness",
                                    side_effect=lambda *a, **k: "working"):
                jobs = dispatch.collect(jobs_path=jobs_log)

            self.assertEqual(len(jobs), 1)
            job = jobs[0]
            self.assertEqual(job.key, "drill")
            self.assertEqual(job.mode, "loop/drill")
            self.assertEqual(job.qa, "quick")
            self.assertEqual(job.harness, "codex")
            self.assertEqual(job.worker_role, "g6_worktree_dispatch")
            self.assertEqual(job.capability_owner, "drill")
            self.assertEqual(job.status, "open")
            self.assertEqual(job.source, "jobs")

    def test_jobs_log_pipe_metadata_surfaces_depth_two_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            worktree = os.path.join(tmp, "wt")
            os.makedirs(worktree, exist_ok=True)
            row = "\t".join([
                "2026-07-05T01:00:00+00:00", "open", "repo", worktree,
                "child-worker",
                "capability=autopilot-code,mode=verify,qa=adversarial,"
                "depth=2,harness=codex,parent=owner-job,parent_sid=codex-main,intensity=adversarial,"
                "worker_type=review,assigned_contract=code-test,"
                "worker_role=verifier,owner=autopilot-code,"
                "model_profile=balanced-deep,model_tier=deep,profile_granularity=full,"
                "parallel_group=impl-review,replica_group=impl-review,"
                "batch_perspective=failure-mode-review,batch_parallel_leg_index=2,"
                "batch_declared_size=3,reasoning=medium",
            ])
            with open(jobs_log, "w") as f:
                f.write(row + "\n")

            with mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
                 mock.patch.object(dispatch, "_live_claude_cwds", return_value={}), \
                 mock.patch.object(dispatch, "_job_liveness",
                                    side_effect=lambda *a, **k: "working"):
                jobs = dispatch.collect(jobs_path=jobs_log)

            self.assertEqual(len(jobs), 1)
            job = jobs[0]
            self.assertEqual(job.key, "code")
            self.assertEqual(job.mode, "verify")
            self.assertEqual(job.qa, "adversarial")
            self.assertEqual(job.depth, 2)
            self.assertEqual(job.harness, "codex")
            self.assertEqual(job.parent_slug, "owner-job")
            self.assertEqual(job.parent_sid, "codex-main")
            self.assertIsNone(job.parent_cwd)
            self.assertTrue(job.is_child)
            self.assertEqual(job.intensity, "adversarial")
            self.assertEqual(job.worker_type, "review")
            self.assertEqual(job.assigned_contract, "code-test")
            self.assertEqual(job.worker_role, "verifier")
            self.assertEqual(job.capability_owner, "autopilot-code")
            self.assertEqual(job.model_profile, "balanced-deep")
            self.assertEqual(job.model_tier, "deep")
            self.assertEqual(job.profile_granularity, "full")
            self.assertEqual(job.parallel_group, "impl-review")
            self.assertEqual(job.perspective, "failure-mode-review")
            self.assertEqual((job.parallel_leg_index, job.parallel_leg_count), (2, 3))
            self.assertEqual(job.effort, "medium")

    def test_legacy_jobs_log_infers_harness_from_runtime_model_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_log = os.path.join(tmp, "jobs.log")
            worktree = os.path.join(tmp, "wt")
            os.makedirs(worktree, exist_ok=True)
            rows = [
                "\t".join([
                    "2026-07-05T01:00:00+00:00", "open", "repo", worktree,
                    "legacy-codex",
                    "capability=audit,mode=qa/test,qa=quick,intensity=quick,"
                    "depth=1,model=gpt-test,reasoning=low,approval=never",
                ]),
                "\t".join([
                    "2026-07-05T01:00:01+00:00", "open", "repo", worktree,
                    "legacy-opencode",
                    "capability=audit,mode=qa/test,qa=quick,intensity=quick,"
                    "depth=1,model=provider/test,variant=low",
                ]),
                "\t".join([
                    "2026-07-05T01:00:02+00:00", "open", "repo", worktree,
                    "legacy-claude",
                    "capability=audit,mode=ops/verification,qa=quick,intensity=quick,"
                    "depth=1,model=sonnet,effort=medium",
                ]),
            ]
            with open(jobs_log, "w") as f:
                f.write("\n".join(rows) + "\n")

            with mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
                 mock.patch.object(dispatch, "_live_claude_cwds", return_value={}), \
                 mock.patch.object(dispatch, "_dispatch_liveness",
                                    side_effect=lambda *a, **k: "working"):
                jobs = dispatch.collect(jobs_path=jobs_log)

            by_slug = {j.slug: j for j in jobs}
            self.assertEqual(by_slug["legacy-codex"].harness, "codex")
            self.assertEqual(by_slug["legacy-opencode"].harness, "opencode")
            self.assertEqual(by_slug["legacy-claude"].harness, "claude")


# --- fleet UI v2: SD-F4 tolerant pipe parsing + SD-F1~F3 stage rows + F-9~F-13 readability ---
class TolerantPipeParsingTest(unittest.TestCase):
    """SD-F4 continuation tokenizer — comma/space tolerant, value-internal-space safe."""

    def test_parse_pipe_space_separated_row(self):
        fields = dispatch._parse_pipe_meta("capability=code a=1 b=2 c=3")
        self.assertEqual(fields["a"], "1")
        self.assertEqual(fields["b"], "2")
        self.assertEqual(fields["c"], "3")
        self.assertEqual(fields["capability"], "code")

    def test_parse_pipe_value_internal_space(self):
        fields = dispatch._parse_pipe_meta("model_role=deep maker,model=opus")
        self.assertEqual(fields["model_role"], "deep maker")
        self.assertEqual(fields["model"], "opus")

    def test_parse_pipe_continuation_then_field(self):
        # N2 — a continuation (value-internal space) followed by MORE key=value pairs must not
        # get swallowed into the continuation; the next `=`-bearing token starts a fresh pair.
        fields = dispatch._parse_pipe_meta(
            "capability=code,model_role=deep maker,model=opus,qa=quick")
        self.assertEqual(fields["capability"], "code")
        self.assertEqual(fields["model_role"], "deep maker")
        self.assertEqual(fields["model"], "opus")
        self.assertEqual(fields["qa"], "quick")

    def test_parse_pipe_unknown_key_ignored(self):
        fields = dispatch._parse_pipe_meta("capability=code,bogus=nonsense,qa=quick")
        self.assertEqual(fields["capability"], "code")
        self.assertEqual(fields["qa"], "quick")
        # unknown key is stored but nothing reads it — the point is it doesn't crash and
        # doesn't corrupt the known fields.
        self.assertEqual(fields.get("bogus"), "nonsense")

    def test_canonical_comma_pipe_still_parses_unchanged(self):
        # R1 regression guard alongside the existing D5 class — continuation tokenizer must
        # not disturb the canonical comma-only form.
        fields = dispatch._parse_pipe_meta(
            "capability=autopilot-code,mode=verify,qa=adversarial,depth=2,"
            "worker_role=verifier,owner=autopilot-code")
        self.assertEqual(fields["_name"], "code")
        self.assertEqual(fields["mode"], "verify")
        self.assertEqual(fields["qa"], "adversarial")
        self.assertEqual(fields["depth"], "2")
        self.assertEqual(fields["worker_role"], "verifier")
        self.assertEqual(fields["owner"], "autopilot-code")


@mock.patch.object(render, "_SHOW_ALL", True)
class StageWorkerRenderTest(unittest.TestCase):
    """SD-F1/F-15 — child name is humanized; its options cell names the assigned skill."""

    def test_stage_worker_rows_render_stage_labels(self):
        cases = [
            ("code-plan", "plan"),
            ("code-execute", "exec"),
            ("code-test", "test"),
            ("code-report", "report"),
        ]
        for worker_role, label in cases:
            # D2 (test_round1.md): a live depth-2 stage worker's `j.key` IS its capability
            # (collectors/dispatch.py `pname = meta["capability"]`, e.g. "code-execute") — the
            # old fixture used key="code" (the depth-1 conductor's track key), which masked the
            # D1 raw-prefix leak since "code: " looks like a legitimate label already.
            job = DispatchJob(key=worker_role, slug="stage-job", depth=2, worker_role=worker_role,
                              intensity="strong", liveness="working")
            lines = build_observed_lines([], [job], section="both", narrow=False, malformed=0,
                                        layout="wide")
            text = "\n".join("".join(part for part, _key in line) for line in lines if line)
            self.assertIn(label + " stage-job", text)
            self.assertIn(worker_role + "(strong)", text)
            # the raw capability key must never leak as a breadcrumb prefix (D1) — only its
            # humanized _STAGE_ROLE label may drive the micro-status. It is intentionally
            # present in the options cell as the child's assigned skill.
            self.assertNotIn(worker_role + ":", text)

    def test_g_case_prefix_general_rule_matches_known_drill_cases(self):
        # N1 — the general rule replacing the removed g6/g9 hardcoded _ROLE_SHORT entries must
        # still shrink live drill/loop case ids to their gN prefix.
        self.assertEqual(render._short_role("g9_cross_harness_depth2_dispatch"), "g9")
        self.assertEqual(render._short_role("g6_worktree_dispatch"), "g6")
        self.assertEqual(render._short_role("g8b_design_verifier_clean_pass"), "g8b")


class QuickDispatchRenderTest(unittest.TestCase):
    def test_quick_depth_one_renders_single_quick_exec_breadcrumb(self):
        job = DispatchJob(key="code", slug="quick-worker", depth=1, intensity="quick",
                          liveness="working", worker_role="capability-owner")
        texts = []
        texts.append("\n".join("".join(part for part, _key in line)
                                 for line in build_observed_lines([], [job], section="both",
                                                                 narrow=False, malformed=0,
                                                                 layout="wide") if line))
        l1, l2 = render._dispatch_row_2line(job)
        texts.append("".join(part for part, _key in l1 + l2))
        for text in texts:
            self.assertIn("quick/exec", text)
            self.assertEqual(text.count("quick/exec"), 1)
            self.assertNotIn("plan ›", text)
            self.assertNotIn("exec ›", text)
            self.assertNotIn("test ›", text)


@mock.patch.object(render, "_SHOW_ALL", True)
class ConductorBreadcrumbTest(unittest.TestCase):
    """A conductor breadcrumb is projection-backed and never selects a first child."""

    def _stage_keys(self, lines, anchor_text):
        # anchor on the role tag ("owner"), not the slug — the dispatch name column
        # (_compact_dispatch_name) can tail-cut a long slug before this test's assertions run.
        # F-15b P1-5: a stage BEFORE the active one carries a done "✓" suffix (e.g. "plan✓") —
        # strip it here so lookups stay keyed by the bare stage word.
        for ln in lines:
            if ln and any(t == anchor_text for t, _k in ln):
                return {t.rstrip("✓"): k for t, k in ln
                        if t.rstrip("✓") in
                        ("plan", "exec", "test", "search", "analyze", "report")}
        return None

    def test_research_owner_prepares_while_search_worker_uses_search_hue(self):
        conductor = DispatchJob(key="research", slug="research-topic", depth=1,
                                liveness="working", stage="research",
                                worker_role="capability-owner")
        child = DispatchJob(key="research", slug="topic-search", depth=2,
                            parent_slug="research-topic", worker_role="stage-search",
                            liveness="working")

        def status_keys(blink_on):
            with mock.patch.object(render, "_BLINK_ON", blink_on):
                lines = build_observed_lines([], [conductor, child], section="both", narrow=False,
                                            malformed=0, layout="wide")
            return ({t: k for line in lines if line for t, k in line
                     if t in ("preparing…", "running")})

        on, off = status_keys(True), status_keys(False)
        self.assertEqual(on, {"preparing…": "stg0_on", "running": "stg0_on"})
        self.assertEqual(off, {"preparing…": "stg0_off", "running": "stg0_off"})

    def test_owner_does_not_fabricate_track_while_exec_worker_keeps_exec_hue(self):
        conductor = DispatchJob(key="code", slug="fleet-ui-v2", depth=1, liveness="idle",
                                stage="plan", worker_role="capability-owner")
        child = DispatchJob(key="code", slug="fleet-ui-v2-exec", depth=2,
                            parent_slug="fleet-ui-v2", worker_role="code-execute",
                            liveness="working")
        with mock.patch.object(render, "_BLINK_ON", True):
            lines = build_observed_lines([], [conductor, child], section="both", narrow=False,
                                        malformed=0, layout="wide")
        # F-67: the working exec child makes the UNIT active, so the owner's
        # honest preparing token now pulses with the shared blink instead of
        # sitting steady-lit while the card visibly works.
        self.assertEqual([k for line in lines if line for t, k in line if t == "preparing…"],
                         ["stg0_on"])
        self.assertEqual([k for line in lines if line for t, k in line if t == "running"],
                         ["stg1_on"])
        self.assertEqual(self._stage_keys(lines, "owner"), {})

    def test_zero_evidence_owner_prepares_when_child_is_not_working(self):
        # v16: a direct-construction job with no route/registry/artifact evidence at all
        # resolves to WorkProjection source="none", so the legacy compatibility `stage`
        # field is no longer fabricated from a static argv value — the breadcrumb instead
        # renders one honest preparation state rather than previewing a track the projection
        # authority never actually observed.
        conductor = DispatchJob(key="code", slug="fleet-ui-v2", depth=1, liveness="idle",
                                stage="test", worker_role="capability-owner")
        child = DispatchJob(key="code", slug="fleet-ui-v2-exec", depth=2,
                            parent_slug="fleet-ui-v2", worker_role="code-execute",
                            liveness="done")
        lines = build_observed_lines([], [conductor, child], section="both", narrow=False,
                                    malformed=0, layout="wide")
        self.assertEqual(self._stage_keys(lines, "owner"), {})
        self.assertEqual([k for line in lines if line for t, k in line if t == "preparing…"],
                         ["stg0_off"])

    def test_report_worker_running_uses_report_hue_without_owner_track(self):
        conductor = DispatchJob(key="code", slug="fleet-ui-v2", depth=1, liveness="idle",
                                stage="test", worker_role="capability-owner")
        child = DispatchJob(key="code", slug="fleet-ui-v2-report", depth=2,
                            parent_slug="fleet-ui-v2", worker_role="code-report",
                            liveness="working")
        with mock.patch.object(render, "_BLINK_ON", True):
            lines = build_observed_lines([], [conductor, child], section="both", narrow=False,
                                        malformed=0, layout="wide")
        self.assertEqual(self._stage_keys(lines, "owner"), {})
        self.assertEqual([k for line in lines if line for t, k in line if t == "running"],
                         ["stg3_on"])


class IntegratedAlertRemovalTest(unittest.TestCase):
    """F-70 — unhealthy evidence remains on rows, never in an integrated alert strip."""

    def _text(self, lines):
        return "\n".join("".join(t for t, _k in ln) for ln in lines if ln)

    def test_dead_jobs_do_not_create_alert_strip(self):
        dead_a = DispatchJob(key="drill", slug="case-a-20260709-11111", liveness="dead")
        dead_b = DispatchJob(key="drill", slug="case-b-20260709-22222", liveness="dead")
        lines = build_observed_lines([], [dead_a, dead_b], section="both", narrow=False,
                                    malformed=0, layout="wide")
        self.assertNotIn("  alert ", self._text(lines))
        self.assertNotIn("dead jobs", self._text(lines))

    def test_stale_job_remains_visible_without_alert_strip(self):
        stale = DispatchJob(key="drill", slug="lone-case-20260709-33333", liveness="stale")
        lines = build_observed_lines([], [stale], section="both", narrow=False, malformed=0,
                                    layout="wide")
        text = self._text(lines)
        self.assertNotIn("  alert ", text)
        self.assertIn("lone-case-20260709-33333", text)


class ResidueDisplayTest(unittest.TestCase):
    """stale-residue-1002: name the process a finished worker left running."""

    def _job(self):
        job = DispatchJob(
            key="code", slug="slice", cwd="/work/repo", harness="claude",
            source="jobs", status="open", depth=2, dispatch_depth=2,
            attempt_id="att-residue", attempt_contract_status="current",
            registered_worker=True,
        )
        job._registry_metadata = {"attempt_id": "att-residue"}
        return job

    def _observed(self):
        from dispatch_contract import ObservedAttemptLiveness
        return ObservedAttemptLiveness(
            state="alive", reason="registry-terminal-process-live",
            process_state="live", process_reason="attempt-descendant-live")

    def test_residue_pid_is_collected_for_a_live_residue_row(self):
        job = self._job()
        with patch_split(dispatch, "observed_attempt_liveness", return_value=self._observed()), \
             mock.patch.object(dispatch, "tagged_residue_receipt", return_value=True), \
             mock.patch.object(dispatch, "residue_live_pids", return_value=(753216,)):
            dispatch._dispatch_liveness(job, now=1000.0, track=False)
        self.assertEqual(job.residue_pids, [753216])
        self.assertEqual(job.state_evidence["residue_pids"], [753216])

    def test_residue_pid_is_absent_without_a_residue_receipt(self):
        job = self._job()
        with patch_split(dispatch, "observed_attempt_liveness", return_value=self._observed()), \
             mock.patch.object(dispatch, "residue_live_pids", return_value=(753216,)) as probe:
            dispatch._dispatch_liveness(job, now=1000.0, track=False)
        probe.assert_not_called()
        self.assertIsNone(job.residue_pids)

    def test_residue_pid_is_rendered_on_the_row(self):
        job = DispatchJob(key="code", slug="slice", cwd="/work/repo", harness="claude",
                          depth=1, dispatch_depth=1, liveness="working",
                          residue_pids=[753216])
        lines = build_observed_lines([], [job], section="dispatch", narrow=False,
                                    malformed=0, layout="wide")
        text = "\n".join("".join(part for part, _key in line) for line in lines if line)
        self.assertIn("left pid 753216", text)


class TickReuseTest(unittest.TestCase):
    """Unchanged files reuse their parse across ticks; any stat change rereads."""

    def test_stat_memo_reuses_unchanged_log_and_rereads_on_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "attempt.log")
            Path(path).write_text('{"type":"item.started"}\n', encoding="utf-8")
            cache, calls = {}, []

            def read(target):
                calls.append(target)
                return dispatch.terminal_envelope_observed(target)

            self.assertFalse(dispatch._stat_memo(cache, path, read))
            self.assertFalse(dispatch._stat_memo(cache, path, read))
            self.assertEqual(len(calls), 1)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write('{"type":"turn.completed"}\n')
            self.assertTrue(dispatch._stat_memo(cache, path, read))
            self.assertEqual(len(calls), 2)
            os.unlink(path)
            self.assertFalse(dispatch._stat_memo(cache, path, read))
            self.assertNotIn(path, cache)

    def test_parse_pipe_meta_returns_independent_copies(self):
        pipe = "capability=autopilot-code,mode=dev"
        first = dispatch._parse_pipe_meta(pipe)
        first["mode"] = "mutated"
        self.assertEqual(dispatch._parse_pipe_meta(pipe)["mode"], "dev")


class FastFirstPublicationTest(unittest.TestCase):
    """First live snapshot: classification inputs attached, display details deferred.

    ``fast_first`` keeps exact PID/start, registry tuples, and every field the
    single classifier reads (runtime session/activity association), while
    display-only fills (sidecar titles, rollout fallback, sub-agent scans)
    stay empty the way unscanned attempts already look. The next full
    snapshot fills them; cheap exact sidecar NOW remains in both passes.
    ``--once``/JSON always takes the full pass.
    """

    ATTEMPT = "att-fastfirst-1"
    THREAD = "THREAD-1"

    def _write_registry(self, root):
        jobs = os.path.join(root, "jobs.log")
        logs = os.path.join(root, "logs")
        os.makedirs(logs)
        log = os.path.join(logs, "worker.%s.codex.jsonl" % self.ATTEMPT)
        with open(log, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "thread.started",
                                     "thread_id": self.THREAD}) + "\n")
            handle.write(json.dumps({
                "type": "dispatch.supervisor.token_usage",
                "thread_id": self.THREAD, "turn_id": "TURN-1",
                "timestamp": "2026-10-06T00:00:00Z",
                # No model_context_window: attempt telemetry alone cannot pin
                # a percentage, so the full pass takes the rollout fallback
                # while the fast pass honestly leaves context unknown.
                "token_usage": {
                    "last": {"total_tokens": 4000},
                    "total": {"input_tokens": 1000, "cached_input_tokens": 2000,
                              "output_tokens": 3000, "reasoning_output_tokens": 400,
                              "total_tokens": 5000},
                }}) + "\n")
        metadata = (
            "attempt_schema_version=2,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            "fallback_hop=same-harness-headless,harness=codex,"
            "dispatch_depth=1,worker_type=worker,attempt_id=%s,"
            "pid=99999991,pid_start=1,pgid=99999991,"
            "launch_lifecycle=foreground-scoped,"
            "log_file=%s" % (self.ATTEMPT, log)
        )
        with open(jobs, "w", encoding="utf-8") as handle:
            handle.write("2026-10-06T00:00:00Z\topen\t%s\t%s\tfast-1\t%s\n"
                         % (root, root, metadata))
        titles_dir = os.path.join(root, "titles", "codex")
        os.makedirs(titles_dir)
        with open(os.path.join(titles_dir, "dispatch-%s.json" % self.ATTEMPT),
                  "w", encoding="utf-8") as handle:
            json.dump({"title": "Fixture Title", "ts": 2000000000,
                       "source": "fixture", "offset": 0,
                       "summary": "Fixture Summary",
                       "summary_ts": 2000000000}, handle)
        return jobs

    def _collect(self, jobs, fast_first):
        with mock.patch.object(dispatch, "_scan_processes", return_value=[]), \
             mock.patch.object(dispatch, "_live_attempt_ids", return_value=set()), \
             mock.patch.object(dispatch, "_dispatch_liveness", return_value="working"), \
             mock.patch.object(dispatch, "_codex_attempt_rollout",
                               return_value=None) as rollout:
            found = dispatch.collect(jobs_path=jobs, fast_first=fast_first)
        by_attempt = {job.attempt_id: job for job in found}
        return by_attempt[self.ATTEMPT], rollout

    def test_fast_first_keeps_classification_inputs_and_defers_display(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = self._write_registry(tmp)
            before = Path(jobs).read_bytes()
            env = {"HOME": tmp, "AGENT_HOME": tmp,
                   "AGENT_DISPATCH_JOBS": jobs,
                   "FLEET_TITLE_STATE_DIR": os.path.join(tmp, "titles"),
                   "CODEX_HOME": os.path.join(tmp, "codex-home"),
                   "CLAUDE_CONFIG_DIR": os.path.join(tmp, "claude-home")}
            with mock.patch.dict(os.environ, env, clear=True):
                fast, fast_rollout = self._collect(jobs, True)
                full, full_rollout = self._collect(jobs, False)
            # No rows gained or lost; exact registry identity identical.
            self.assertEqual(fast.attempt_id, self.ATTEMPT)
            self.assertEqual((fast.pid, full.pid), (99999991, 99999991))
            self.assertEqual(fast.liveness, full.liveness)
            # Classification inputs the single classifier reads are attached
            # in both passes; nothing is estimated.
            self.assertEqual(fast._runtime_session_id, self.THREAD)
            self.assertEqual(full._runtime_session_id, self.THREAD)
            self.assertEqual(fast._runtime_activity["thread_id"], self.THREAD)
            self.assertEqual(full._runtime_activity["thread_id"], self.THREAD)
            self.assertEqual(fast._transcript_path, full._transcript_path)
            self.assertIsNotNone(fast._transcript_path)
            # Titles defer, but exact cheap NOW is basic observed state.
            self.assertIsNone(fast.title)
            self.assertEqual(full.title, "Fixture Title")
            self.assertEqual(fast.summary, "Fixture Summary")
            self.assertEqual(full.summary, "Fixture Summary")
            self.assertEqual(fast.summary_ts, full.summary_ts)
            # Attempt-log telemetry is free math: identical in both passes.
            self.assertEqual((fast.active_context_tokens,
                              full.active_context_tokens), (4000, 4000))
            self.assertIsNone(fast.ctx_pct)
            self.assertIsNone(full.ctx_pct)
            # The rollout fallback (extra file discovery) runs only full.
            self.assertEqual(fast_rollout.call_count, 0)
            self.assertEqual(full_rollout.call_count, 1)
            # Collection itself writes nothing back.
            self.assertEqual(Path(jobs).read_bytes(), before)

    def test_collect_all_threads_fast_first_to_dispatch(self):
        # The internal hint reaches dispatch only on the fast path; every
        # existing caller without it keeps the old call shape (--once/JSON
        # output unchanged), so old test doubles keep working.
        with tempfile.TemporaryDirectory() as tmp:
            jobs = os.path.join(tmp, "jobs.log")
            open(jobs, "w").close()
            with mock.patch.dict(os.environ, {
                "AGENT_DISPATCH_JOBS": jobs,
                "AGENT_RESOURCE_RUN_INDEX": os.path.join(
                    tmp, "resource-runs.index.json"),
            }):
                with mock.patch.object(dispatch, "collect", return_value=[]), \
                     mock.patch("fleet.collectors.procscan.scan", return_value=[]):
                    fleet_collectors.collect_all(fast_first=True)
                    self.assertTrue(dispatch.collect.call_args.kwargs.get("fast_first", False))
                with mock.patch.object(dispatch, "collect", return_value=[]), \
                     mock.patch("fleet.collectors.procscan.scan", return_value=[]):
                    fleet_collectors.collect_all()
                    self.assertNotIn("fast_first", dispatch.collect.call_args.kwargs)


class AttemptStallProjectionTest(unittest.TestCase):
    def test_current_stall_advisory_overlays_working_without_changing_liveness(self):
        observation = {"state": "stalled", "reason": "no-comparable-progress",
                       "attempt_id": "att-stall", "route_id": "rt-stall",
                       "route_node": "execute", "observed_at": 700.0,
                       "last_progress_at": 100.0, "quiet_windows": 2}
        job = DispatchJob(key="code", route_id="rt-stall", route_node="execute",
                          attempt_id="att-stall", status="running", liveness="working",
                          elapsed_min=12, stall_observation=observation)
        node = route._node_state("execute", [job], {}, now=700.0)
        self.assertEqual(node["state"], "attention")
        self.assertIsNone(node["pid"])
        self.assertEqual(job.liveness, "working")
        for width in (100, 140, 168):
            text, color, _mark = render._route_node_text({"id": "execute", **node})
            with self.subTest(width=width):
                self.assertIn("! stalled 10m", text)
                self.assertLessEqual(render._dw(text), width)
                self.assertEqual(color, "lvl_y")
        job.stall_observation["state"] = "unknown"
        node = route._node_state("execute", [job], {}, now=700.0)
        text, _color, _mark = render._route_node_text({"id": "execute", **node})
        self.assertIn("! check 10m", text)
        job.stall_observation = None
        self.assertEqual(route._node_state("execute", [job], {}, now=700.0)["state"], "active")

    def test_reconciling_gate_and_current_marker_keep_their_existing_precedence(self):
        stall = {"state": "stalled", "attempt_id": "att-stall", "route_id": "rt-stall",
                 "route_node": "execute", "observed_at": 700.0, "last_progress_at": 100.0}
        reconciling = DispatchJob(key="code", route_id="rt-stall", route_node="execute",
            attempt_id="att-stall", status="open", liveness="stale", stall_observation=stall,
            state_evidence={"attempt": {"state": "stale", "source": "shared-observer",
                "rule": "terminal-observed/reconcile-needed", "attempt_id": "att-stall",
                "route_id": "rt-stall", "route_node": "execute",
                "observed_liveness": {"state": "reconcile-needed"}}})
        self.assertEqual(route._node_state("execute", [reconciling], {}, now=700.0)["state"],
                         "reconciling")
        marked = route._node_state("execute", [reconciling], {}, now=700.0,
                                   completion_marked=True)
        self.assertEqual(marked["state"], "done")


if __name__ == "__main__":
    unittest.main(verbosity=2)
