#!/usr/bin/env python3
"""`autopilot-design --capability-mode media`: the optional `render` stage and its media checks.

Real compose and the real registry. A route that renders keeps its folder (no new worktree: the
`render-output` scope is not a source change), the render result stays in `out/`, the verifier's
media branch names measurable checks, and only the media mode may name `render`. Media files here
are tiny synthetic bytes (a Python `wave` file, a short ffmpeg lavfi clip when ffmpeg exists).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import re
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

os.environ["FLEET_NOW_LANG"] = "Korean"  # the card screens are Korean (tools/i18n/ui_text.py)

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


C = _load("route_for_media_in_design", HERE / "capability_route.test.py")
R = C.R
import artifact_context  # noqa: E402
import owner_write_advisory  # noqa: E402
import worker_bootstrap as W  # noqa: E402
from fleet import session_panel  # noqa: E402

GRAPH = "build,render,visual-verify,critic-review"
INTENSITIES = ("standard", "strong", "thorough", "adversarial")
FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


def _flat(text):
    return " ".join(text.split())


def _unit_text(name):
    return (ROOT / "roles" / "units" / "design" / f"{name}.md").read_text(encoding="utf-8")


class MediaRouteTest(unittest.TestCase):
    def setUp(self):
        self.h = C.TestRoute()
        self.h.setUp()
        self.addCleanup(self.h.tearDown)
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        # An isolated example: a git folder holding project files and an earlier render result.
        self.project = Path(self.scratch.name) / "project"
        (self.project / "out" / "cache").mkdir(parents=True)
        (self.project / "src").mkdir()
        (self.project / "src" / "scene.txt").write_text("scene one\n", encoding="utf-8")
        (self.project / "out" / "final.mp4").write_bytes(b"fake-mp4-bytes")
        (self.project / "out" / "cache" / "scene1.bin").write_bytes(b"cached-scene")
        for command in (["init", "-q"], ["add", "-A"],
                        ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(self.project), *command], check=True, capture_output=True)

    def compose(self, **kw):
        h = self.h
        rows = [h.nested(parent="claude", child="claude"), h.nested(parent="claude", child="codex")]
        for row in rows:  # the evidence names the folder the route is composed for
            row["checked_worktree"] = str(self.project.resolve())
        args = dict(capability="autopilot-design", capability_mode="media", shape="staged", graph=GRAPH,
                    slug="media-x", cwd=self.project, artifact_root=Path(self.scratch.name) / "artifacts",
                    dispatch_evidence=h.dispatch(*rows),
                    unassigned=True)
        args.update(kw)
        return R.compose_route(**args)

    def snapshot(self):
        return {str(p.relative_to(self.project)): p.read_bytes()
                for p in sorted((self.project / "out").rglob("*")) if p.is_file()}

    def test_media_mode_opens_the_four_stage_team_graph_in_place(self):
        before = self.snapshot()
        route = self.compose()
        nodes = {n["id"]: n for n in route["nodes"]}
        self.assertEqual(list(nodes), ["build", "render", "visual-verify", "critic-review"])
        self.assertEqual(nodes["render"]["depends_on"], ["build"])
        self.assertEqual(nodes["visual-verify"]["depends_on"], ["render"])
        self.assertEqual(nodes["render"]["unit"], "design/maker")
        self.assertEqual(route["capability_mode"], "media")
        self.assertEqual(route["cwd"], str(self.project))          # the folder stays where it was
        self.assertFalse(route.get("worktree"))                    # and no new worktree is made
        self.assertFalse(R._isolates_worktree(route))
        self.assertEqual(self.snapshot(), before)                  # out/ and its cache are untouched
        R.verify_route(route, self.project)

    def test_render_output_is_not_a_source_change(self):
        self.assertFalse(owner_write_advisory.worktree_mutating_scope("render-output"))
        self.assertTrue(owner_write_advisory.worktree_mutating_scope("source/**"))
        self.assertTrue(owner_write_advisory.worktree_mutating_scope("target-artifact"))
        self.assertEqual(artifact_context.classify_scope("render-output"), "target")
        self.assertEqual(artifact_context.classify_scope("designs/03_components/render/**"), "artifact")
        self.assertFalse(artifact_context.scope_matches("render-output", ["render-output"]))

    def test_only_the_media_mode_offers_render(self):
        for intensity in INTENSITIES:
            with self.subTest(mode="default", intensity=intensity):
                with self.assertRaisesRegex(ValueError, r"^compose-graph-unknown-node:render\b"):
                    self.compose(capability_mode="default", intensity=intensity)
            with self.subTest(mode="media", intensity=intensity):
                route = self.compose(capability_mode="media", intensity=intensity)
                self.assertIn("render", [n["id"] for n in route["nodes"]])
                R.verify_route(route, self.project)
        route = self.compose(capability_mode="default", graph="build,visual-verify,critic-review")
        self.assertEqual([n["id"] for n in route["nodes"]], ["build", "visual-verify", "critic-review"])
        self.assertNotEqual(route["capability_mode"], "media")

    def test_other_modes_keep_their_optional_parts(self):
        registry = R.TOPO.load_registry()
        cases = (
            ("autopilot-lab", "setup", "scaffold,resume-run,run-verify,host-run,handoff"),
            ("autopilot-lab", "eval", "eval-spec,eval-smoke,eval-run,metrics,diagnose,host-run,report"),
            *(("analyze-project", mode, "analysis,qa") for mode in ("code", "doc", "paper")),
        )
        for capability, mode, graph in cases:
            base = R.TOPO.resolve_recipe(registry, capability, mode)
            selected = graph.split(",")
            for intensity in INTENSITIES:
                with self.subTest(capability=capability, mode=mode, intensity=intensity):
                    recipe = R.compose_subgraph_recipe(
                        registry, base, [(node, None) for node in selected],
                        group_intensity=intensity, complete_group_consumers=True, capability_mode=mode,
                    )
                    self.assertEqual(
                        [node["id"] for node in recipe["standard_plus"]["nodes"] if node["id"] in selected],
                        selected,
                    )

    def test_render_is_optional_even_in_media_mode(self):
        route = self.compose(graph="build,visual-verify,critic-review")
        self.assertEqual([n["id"] for n in route["nodes"]], ["build", "visual-verify", "critic-review"])

    def test_the_default_design_graph_has_no_render_and_no_new_mode_by_default(self):
        route = self.compose(capability_mode="default", graph=None)
        self.assertNotIn("render", [n["id"] for n in route["nodes"]])
        self.assertEqual(route["capability_mode"], "default")

    def test_the_card_and_fleet_name_it_a_design_route(self):
        route = self.compose()
        card = R.compose_card(route)
        self.assertIn("autopilot-design · team(standard) build→render→visual-verify→critic-review", card)
        self.assertIn("field design", card)
        row = {"capability": "autopilot-design", "mode": "media", "intensity": "standard"}
        self.assertEqual(session_panel.route_kind(row)["kind_text"], "autopilot-design(media·std)")
        from fleet.explorer import live
        self.assertEqual(live._short_capability("autopilot-design"), "design")

    def test_the_render_worker_is_told_where_to_render_and_others_are_not(self):
        scope = W.NodeScope(output_dir="/art/out", worktree_dir=str(self.project),
                            outputs=("designs/03_components/render/render-notes.md",),
                            write_scope=("render-output", "designs/03_components/render/**"),
                            source="env")
        text = W.node_scope_prompt(scope)
        self.assertIn(f"render_root={self.project}", text)
        self.assertIn("do not copy the folder", text)
        self.assertIn("Tracked source stays read-only", text)
        plain = W.node_scope_prompt(scope._replace(write_scope=("designs/04_review/verify/**",)))
        self.assertNotIn("render_root", plain)


class MediaUnitsTest(unittest.TestCase):
    def test_the_maker_and_verifier_carry_a_media_branch(self):
        maker, verifier, critic = _unit_text("maker"), _unit_text("verifier"), _unit_text("critic")
        maker_flat = _flat(maker)
        for text in (maker, verifier):
            self.assertRegex(text, r"(?m)^branches: \[.*\bmedia\b.*\]$")
            self.assertIn("### Branch: media", text)
        self.assertIn("out/", maker)
        self.assertIn("scene timetable", maker_flat)
        self.assertIn("render-notes.md", maker_flat)
        self.assertIn("media", critic)
        # Not opened or heard means unverified, never a pass.
        branch = verifier.split("### Branch: media", 1)[1].split("### Layer 1", 1)[0]
        self.assertIn("unavailable", branch)
        self.assertIn("미확인", branch)
        self.assertIn("never `done`", branch)

    def test_media_render_checks_all_write_targets_before_execution(self):
        media = _flat(_unit_text("maker").partition("### Branch: media")[2])
        self.assertRegex(
            media, r"Before running the command, .*outputs, caches and side files.*`realpath`"
                   r".*`git ls-files -- <path>`.*Stop and report.*outside the project or tracked",
        )

    def test_media_critic_reads_the_verifiers_saved_stills(self):
        path = "`designs/04_review/verify/stills/`"
        self.assertIn(path, _unit_text("verifier"))
        self.assertIn(f"read the verifier's extracted stills from {path}", _flat(_unit_text("critic")))

    def test_media_sound_requires_listening_as_well_as_measurements(self):
        verifier = _flat(_unit_text("verifier"))
        self.assertIn("If you cannot listen, record `audio check: unavailable`", verifier)
        self.assertIn("measurements alone never qualify as `done`", verifier)

    def test_the_capability_and_workflow_name_the_mode_and_the_choice(self):
        capability = _flat((ROOT / "capabilities" / "autopilot-design.md").read_text(encoding="utf-8"))
        self.assertIn("--capability-mode media --shape team --graph build,render,visual-verify,critic-review",
                      capability)
        self.assertIn("as-is / segment to fix / hold", capability)
        workflow = (ROOT / "core" / "WORKFLOW.md").read_text(encoding="utf-8")
        self.assertIn("autopilot-design --capability-mode media", workflow)
        manifest = json.loads((ROOT / "harness-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["capabilities"]["autopilot-design"]["modes"], ["default", "media"])


def _verifier_command(prefix):
    """The one backticked command of the verifier's media branch that starts with `prefix`."""
    branch = _unit_text("verifier").split("### Branch: media", 1)[1].split("### Layer 1", 1)[0]
    flat = " ".join(branch.split())
    found = re.search(r"`(%s[^`]*)`" % re.escape(prefix), flat)
    return found.group(1) if found else None


def _write_wav(path, seconds, rate=8000, silent_tail=0.0):
    frames = bytearray()
    for index in range(int(seconds * rate)):
        loud = index < int((seconds - silent_tail) * rate)
        frames += (b"\x20\x4e" if (index // 20) % 2 and loud else b"\x00\x00")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))


class MediaLengthTest(unittest.TestCase):
    """The length half of the check needs no media tool: a synthetic WAV against the timetable."""

    def duration(self, path):
        with wave.open(str(path), "rb") as handle:
            return handle.getnframes() / handle.getframerate()

    def test_a_voice_track_that_drifts_from_the_timetable_is_a_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            good, short = Path(tmp) / "good.wav", Path(tmp) / "short.wav"
            _write_wav(good, 4.0)
            _write_wav(short, 3.0)
            timetable_seconds = 4.0
            self.assertAlmostEqual(self.duration(good), timetable_seconds, delta=0.05)
            self.assertGreater(abs(self.duration(short) - timetable_seconds), 0.5)


@unittest.skipUnless(FFMPEG, "ffmpeg and ffprobe are not installed here")
class MediaVerifierCommandsTest(unittest.TestCase):
    """The commands the verifier's media branch names, run on tiny synthetic clips."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def ff(self, *args, check=True):
        return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], capture_output=True, text=True,
                              check=check)

    def clip(self, name, filtergraph, seconds=2):
        path = self.dir / name
        self.ff("-f", "lavfi", "-i", f"color=c=blue:s=160x90:r=10:d={seconds},{filtergraph}",
                "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-shortest", "-pix_fmt", "yuv420p",
                str(path))
        return path

    def probe_seconds(self, path):
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                              "default=nw=1:nk=1", str(path)], capture_output=True, text=True, check=True).stdout
        return float(out.strip())

    def still_pixel(self, path, second, x, y):
        raw = self.dir / "still.rgb"
        self.ff("-ss", str(second), "-i", str(path), "-an", "-frames:v", "1", "-vf", f"format=rgb24,crop=1:1:{x}:{y}",
                "-f", "rawvideo", "-pix_fmt", "rgb24", str(raw))
        return tuple(raw.read_bytes())

    def test_the_branch_names_the_decode_and_still_commands(self):
        self.assertIn("-xerror", _verifier_command("ffmpeg -xerror") or "")
        self.assertIsNotNone(_verifier_command("ffmpeg -ss"))

    def test_a_truncated_file_fails_the_decode_check(self):
        good = self.clip("good.mp4", "null")
        ok = subprocess.run(["ffmpeg", "-xerror", "-v", "error", "-i", str(good), "-f", "null", "-"],
                            capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0)
        broken = self.dir / "broken.mp4"
        broken.write_bytes(good.read_bytes()[:200])
        bad = subprocess.run(["ffmpeg", "-xerror", "-v", "error", "-i", str(broken), "-f", "null", "-"],
                             capture_output=True, text=True)
        self.assertNotEqual(bad.returncode, 0)

    def test_a_cover_over_the_caption_area_shows_up_in_the_extracted_still(self):
        bare = self.clip("bare.mp4", "null")
        covered = self.clip("covered.mp4", "drawbox=x=0:y=60:w=160:h=30:color=red:t=fill")
        for got, want in ((self.still_pixel(bare, 1, 80, 75), (0, 0, 255)),      # lossy codec: near, not exact
                          (self.still_pixel(covered, 1, 80, 75), (255, 0, 0))):
            self.assertTrue(all(abs(a - b) <= 12 for a, b in zip(got, want)), (got, want))

    def test_a_voice_track_longer_than_the_picture_is_a_length_mismatch(self):
        timetable_seconds = 2.0
        fine = self.clip("fine.mp4", "null", seconds=2)
        long_audio = self.dir / "long.mp4"
        self.ff("-f", "lavfi", "-i", "color=c=blue:s=160x90:r=10:d=2", "-f", "lavfi", "-i",
                "sine=frequency=440:duration=5", "-pix_fmt", "yuv420p", str(long_audio))
        self.assertAlmostEqual(self.probe_seconds(fine), timetable_seconds, delta=0.2)
        self.assertGreater(abs(self.probe_seconds(long_audio) - timetable_seconds), 1.0)

    def test_a_black_frame_and_a_silent_stretch_are_detectable(self):
        path = self.dir / "dead.mp4"
        self.ff("-f", "lavfi", "-i", "color=c=black:s=160x90:r=10:d=2", "-f", "lavfi", "-i", "anullsrc=r=8000:d=2",
                "-shortest", "-pix_fmt", "yuv420p", str(path))
        result = subprocess.run(["ffmpeg", "-nostdin", "-i", str(path), "-vf", "blackdetect=d=0.5", "-af",
                                 "silencedetect=n=-50dB:d=0.5", "-f", "null", "-"], capture_output=True, text=True)
        self.assertIn("black_start", result.stderr)
        self.assertIn("silence_start", result.stderr)


if __name__ == "__main__":
    unittest.main()
