#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
"""Raw experiment data gets one place outside the cycle: `raw_data_dir`.

The value is `<raw_data_root>/<project>` when the user's compute-hosts.yaml
names a visible, writable root, else exactly the runtime dir. It reaches the
worker by the runtime_dir path: environment, the prompt's runtime line, and
the three harnesses' write grants (only that project's folder).
"""
import hashlib
import importlib.util
import io
import json
import re
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools"))
import worker_bootstrap as W  # noqa: E402
import dispatch_contract as DC  # noqa: E402
import fixture_processes  # noqa: E402

ADAPTERS = ("claude", "codex", "opencode")
SCRATCH = ("a repository copy or test folder only this stage uses in `mktemp -d`, removed by the same command, "
           "pass or fail (if several commands share it, enter it only as `(cd … && …)` and remove it in the last one)")


def _write_hosts(home: Path, line: str | None) -> Path:
    path = home / ".config" / "hearting" / "compute-hosts.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "schema_version: 1\n# raw_data_root: /commented/out\nhosts:\n"
    if line is not None:
        body = line + "\n" + body
    path.write_text(body, encoding="utf-8")
    return path


def _project(root: Path, name: str = "proj") -> Path:
    artifacts = root / name / ".agent_reports"
    artifacts.mkdir(parents=True)
    return artifacts


def _tree(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


class RawDataDirCandidateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="raw-dir-")
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.home = base / "home"
        self.home.mkdir()
        self.data = base / "data" / "_agent_raw"
        self.data.mkdir(parents=True)
        self.artifacts = _project(base / "work")
        self.env = {"HOME": str(self.home)}
        self.runtime = W.runtime_dir_candidate(self.artifacts, self.env)

    def candidate(self, artifacts=None, env=None):
        artifacts = self.artifacts if artifacts is None else artifacts
        env = self.env if env is None else env
        runtime = W.runtime_dir_candidate(artifacts, env)
        return W.raw_data_dir_candidate(artifacts, runtime, env)

    def test_a_cycle_keeps_its_raw_data_at_its_own_path_below_the_raw_data_dir(self):
        frame = self.artifacts / "campaigns/2026-12_camp/2026-12-23_eval"
        execution = frame / "_internal/executions/cyc_1"
        execution.mkdir(parents=True)
        for cycle in (frame, execution):
            self.assertEqual(W.cycle_raw_data_dir(self.data / "proj", self.artifacts, cycle),
                             str(self.data / "proj" / cycle.relative_to(self.artifacts)))
        alias = self.artifacts.with_name(".claude_reports")
        alias.symlink_to(self.artifacts)            # the same folder by its other name
        self.assertEqual(W.cycle_raw_data_dir("/r/proj", alias, alias / frame.relative_to(self.artifacts)),
                         "/r/proj/campaigns/2026-12_camp/2026-12-23_eval")
        for raw, cycle in (("", frame), (self.data, self.home), (self.data, self.artifacts), (self.data, None)):
            self.assertEqual(W.cycle_raw_data_dir(raw, self.artifacts, cycle), "")

    def test_configured_root_gives_the_project_folder(self):
        _write_hosts(self.home, f"raw_data_root: {self.data}")
        self.assertEqual(self.candidate(), str(self.data / "proj"))
        # A trailing comment and quotes on the one line read the same.
        _write_hosts(self.home, f"raw_data_root: '{self.data}'   # data folder")
        self.assertEqual(self.candidate(), str(self.data / "proj"))

    def test_override_path_of_the_same_file_is_honored(self):
        other = Path(self.tmp.name) / "hosts.yaml"
        other.write_text(f"schema_version: 1\nraw_data_root: {self.data}\nhosts:\n", encoding="utf-8")
        env = {**self.env, "COMPUTE_HOSTS_CONFIG": str(other)}
        self.assertEqual(self.candidate(env=env), str(self.data / "proj"))

    def test_absent_value_falls_back_to_the_exact_runtime_dir(self):
        self.assertEqual(self.candidate(), self.runtime)          # no file at all
        _write_hosts(self.home, None)                              # only a commented line
        self.assertEqual(self.candidate(), self.runtime)
        _write_hosts(self.home, "raw_data_root:")                  # empty value
        self.assertEqual(self.candidate(), self.runtime)
        _write_hosts(self.home, "raw_data_root: relative/path")    # not absolute
        self.assertEqual(self.candidate(), self.runtime)
        # The checkpoint path is then the same, character for character.
        slug_path = "experiments/2026-11-16_x/runs/run-001/ckpt/"
        self.assertEqual(f"{self.candidate()}/{slug_path}", f"{self.runtime}/{slug_path}")

    def test_invisible_root_falls_back(self):
        _write_hosts(self.home, f"raw_data_root: {self.data.parent / 'missing'}")
        self.assertEqual(self.candidate(), self.runtime)
        not_dir = self.data.parent / "file"
        not_dir.write_text("x")
        _write_hosts(self.home, f"raw_data_root: {not_dir}")
        self.assertEqual(self.candidate(), self.runtime)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores mode bits")
    def test_unwritable_root_falls_back(self):
        _write_hosts(self.home, f"raw_data_root: {self.data}")
        self.data.chmod(0o555)
        self.addCleanup(self.data.chmod, 0o755)
        self.assertEqual(self.candidate(), self.runtime)
        # An existing but unwritable project folder falls back too.
        self.data.chmod(0o755)
        (self.data / "proj").mkdir()
        (self.data / "proj").chmod(0o555)
        self.addCleanup((self.data / "proj").chmod, 0o755)
        self.assertEqual(self.candidate(), self.runtime)

    def test_linked_project_names_share_one_folder(self):
        _write_hosts(self.home, f"raw_data_root: {self.data}")
        base = Path(self.tmp.name).resolve() / "projects"
        real = _project(base, "BC_Real")
        (base / "BC_Alias").symlink_to(base / "BC_Real", target_is_directory=True)
        alias = base / "BC_Alias" / ".agent_reports"
        self.assertEqual(self.candidate(artifacts=real), str(self.data / "BC_Real"))
        self.assertEqual(self.candidate(artifacts=alias), str(self.data / "BC_Real"))
        # A linked artifact root name (`.agent_reports` -> `.claude_reports`) too.
        legacy = base / "Legacy"
        (legacy / ".claude_reports").mkdir(parents=True)
        (legacy / ".agent_reports").symlink_to(legacy / ".claude_reports", target_is_directory=True)
        self.assertEqual(self.candidate(artifacts=legacy / ".agent_reports"), str(self.data / "Legacy"))

    def test_folder_that_would_cover_the_project_or_home_falls_back(self):
        work = self.artifacts.parent.parent
        _write_hosts(self.home, f"raw_data_root: {work}")          # <root>/proj is the project itself
        self.assertEqual(self.candidate(), self.runtime)
        _write_hosts(self.home, "raw_data_root: /")
        self.assertEqual(self.candidate(), self.runtime)
        inside_home = self.home / ".local" / "state"                # e.g. the harness state root
        inside_home.mkdir(parents=True)
        _write_hosts(self.home, f"raw_data_root: {inside_home}")
        self.assertEqual(self.candidate(), self.runtime)
        linked = self.data / "proj"
        linked.symlink_to(self.home, target_is_directory=True)     # a link out of the data folder
        _write_hosts(self.home, f"raw_data_root: {self.data}")
        self.assertEqual(self.candidate(), self.runtime)

    def reason(self, artifacts=None, env=None):
        artifacts = self.artifacts if artifacts is None else artifacts
        env = self.env if env is None else env
        runtime = W.runtime_dir_candidate(artifacts, env)
        return W.raw_data_dir_resolution(artifacts, runtime, env)

    def test_a_folder_below_home_is_used_unless_a_dot_folder_is_on_the_way(self):
        plain = self.home / "DB" / "_agent_raw"
        plain.mkdir(parents=True)
        _write_hosts(self.home, f"raw_data_root: {plain}")
        self.assertEqual(self.reason(), (str(plain / "proj"), "configured"))
        for hidden in (".local/state", ".config", ".claude", ".codex", "DB/.cache/raw"):
            (self.home / hidden).mkdir(parents=True, exist_ok=True)
            _write_hosts(self.home, f"raw_data_root: {self.home / hidden}")
            self.assertEqual(self.reason(), (self.runtime, "overlap"), hidden)
        linked = self.home / "shown"                               # a plain name leading to a hidden folder
        linked.symlink_to(self.home / ".config", target_is_directory=True)
        _write_hosts(self.home, f"raw_data_root: {linked}")
        self.assertEqual(self.reason(), (self.runtime, "overlap"))
        dotted = _project(Path(self.tmp.name).resolve() / "dots", ".proj")
        _write_hosts(self.home, f"raw_data_root: {plain}")
        self.assertEqual(self.reason(artifacts=dotted)[1], "overlap")

    def test_home_itself_and_a_folder_holding_it_stay_refused(self):
        base = Path(self.tmp.name).resolve()
        _write_hosts(self.home, f"raw_data_root: {self.home}")     # home named as the root
        self.assertEqual(self.reason(), (self.runtime, "overlap"))
        _write_hosts(self.home, f"raw_data_root: {base}")          # <root>/home is home
        self.assertEqual(self.reason(artifacts=_project(base / "a", "home"))[1], "overlap")
        nested = base / "holder" / "user"                          # <root>/holder holds home
        nested.mkdir(parents=True)
        _write_hosts(nested, f"raw_data_root: {base}")
        self.assertEqual(self.reason(artifacts=_project(base / "b", "holder"), env={"HOME": str(nested)})[1],
                         "overlap")

    def test_the_real_home_is_judged_like_the_home_variable(self):
        real = Path(self.tmp.name).resolve() / "real-home"
        with mock.patch.object(W.Path, "home", return_value=real):
            for folder, reason in (("data/raw", "configured"), (".local/raw", "overlap"), ("", "overlap")):
                (real / folder).mkdir(parents=True, exist_ok=True)
                _write_hosts(self.home, f"raw_data_root: {real / folder}")
                self.assertEqual(self.reason()[1], reason, folder)

    def test_resolution_names_why_each_fallback_happened(self):
        # A reason per fallback; the path is the same one `raw_data_dir_candidate` gives.
        self.assertEqual(self.reason(), (self.runtime, "not-configured"))
        _write_hosts(self.home, None)
        self.assertEqual(self.reason(), (self.runtime, "not-configured"))
        _write_hosts(self.home, f"raw_data_root: {self.data}")
        self.assertEqual(self.reason(), (str(self.data / "proj"), "configured"))
        _write_hosts(self.home, "raw_data_root: relative/path")
        self.assertEqual(self.reason(), (self.runtime, "setting-invalid"))
        _write_hosts(self.home, f"raw_data_root: {self.data.parent / 'missing'}")
        self.assertEqual(self.reason(), (self.runtime, "root-unusable"))
        not_dir = self.data.parent / "file"
        not_dir.write_text("x")
        _write_hosts(self.home, f"raw_data_root: {not_dir}")
        self.assertEqual(self.reason(), (self.runtime, "root-unusable"))
        _write_hosts(self.home, f"raw_data_root: {self.data}")
        (self.data / "proj").symlink_to(self.home, target_is_directory=True)
        self.assertEqual(self.reason(), (self.runtime, "project-folder-unusable"))
        (self.data / "proj").unlink()
        (self.data / "proj").write_text("x")                      # a file where the folder belongs
        self.assertEqual(self.reason(), (self.runtime, "project-folder-unusable"))
        (self.data / "proj").unlink()
        _write_hosts(self.home, f"raw_data_root: {self.artifacts.parent.parent}")
        self.assertEqual(self.reason(), (self.runtime, "overlap"))
        inside_home = self.home / ".local" / "state"
        inside_home.mkdir(parents=True)
        _write_hosts(self.home, f"raw_data_root: {inside_home}")
        self.assertEqual(self.reason(), (self.runtime, "overlap"))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores mode bits")
    def test_resolution_reports_an_unwritable_root_and_project_folder(self):
        _write_hosts(self.home, f"raw_data_root: {self.data}")
        self.data.chmod(0o555)
        self.addCleanup(self.data.chmod, 0o755)
        self.assertEqual(self.reason(), (self.runtime, "root-unusable"))
        self.data.chmod(0o755)
        (self.data / "proj").mkdir()
        (self.data / "proj").chmod(0o555)
        self.addCleanup((self.data / "proj").chmod, 0o755)
        self.assertEqual(self.reason(), (self.runtime, "project-folder-unusable"))

    def test_resolution_without_a_runtime_dir_still_returns_the_candidate(self):
        # No runtime to fall back to: a valid setting gives the same path as before.
        _write_hosts(self.home, f"raw_data_root: {self.data}")
        self.assertEqual(W.raw_data_dir_resolution(self.artifacts, "", self.env),
                         (str(self.data / "proj"), "configured"))
        self.assertEqual(W.raw_data_dir_candidate(self.artifacts, "", self.env), str(self.data / "proj"))
        _write_hosts(self.home, None)
        self.assertEqual(W.raw_data_dir_resolution(self.artifacts, "", self.env), ("", "not-configured"))

    def test_prepare_with_source_reports_a_folder_that_could_not_be_made(self):
        import dispatch_wrapper_common as DWC
        _write_hosts(self.home, f"raw_data_root: {self.data}")
        env = {**self.env}
        found = DWC.prepare_raw_data_root_with_source(str(self.artifacts), self.runtime, env)
        self.assertEqual(found, (str(self.data / "proj"), "configured"))
        self.assertEqual(DWC.prepare_raw_data_root(str(self.artifacts), self.runtime, env), found[0])
        with mock.patch.object(W, "prepare_raw_data_dir", return_value=self.runtime):
            self.assertEqual(DWC.prepare_raw_data_root_with_source(str(self.artifacts), self.runtime, env),
                             (self.runtime, "prepare-failed"))
        _write_hosts(self.home, None)
        self.assertEqual(DWC.prepare_raw_data_root_with_source(str(self.artifacts), self.runtime, env),
                         (self.runtime, "not-configured"))

    def test_prepare_creates_only_the_project_folder(self):
        _write_hosts(self.home, f"raw_data_root: {self.data}")
        candidate = self.candidate()
        self.assertEqual(W.prepare_raw_data_dir(candidate, self.runtime), candidate)
        self.assertTrue(Path(candidate).is_dir())
        self.assertEqual(sorted(os.listdir(self.data)), ["proj"])
        # The runtime fallback is returned untouched; a vanished root falls back.
        self.assertEqual(W.prepare_raw_data_dir(self.runtime, self.runtime), self.runtime)
        self.assertEqual(W.prepare_raw_data_dir(str(self.data.parent / "gone" / "proj"), self.runtime),
                         self.runtime)

    def test_prompt_names_the_folder_the_close_reads(self):
        _write_hosts(self.home, f"raw_data_root: {self.data}")
        for cycle in ("campaigns/2026-12-01_camp/2026-12-23_eval",
                      "campaigns/2026-12-01_camp/2026-12-23_eval/_internal/executions/2026-12-23_run"):
            output = self.artifacts / cycle / "artifacts"
            raw = f"{self.data}/proj"
            for env in ({}, {"AGENT_ARTIFACT_CYCLE_DIR": str(self.artifacts / cycle)}):
                prompt = W.artifact_context_prompt({
                    "AGENT_ARTIFACT_ROOT": str(self.artifacts), "AGENT_ARTIFACT_CYCLE_ID": "cyc_x",
                    "AGENT_ARTIFACT_OUTPUT_DIR": str(output), "AGENT_RUNTIME_DIR": "/p/.agent_runtime",
                    "AGENT_RAW_DATA_DIR": raw, **env})
                self.assertEqual(len(prompt.splitlines()), 5, prompt)
                self.assertIn("- Put environments, caches, external checkouts kept for later work under runtime_dir; "
                              f"{SCRATCH}; raw results under {raw}/{cycle} (this cycle's folder in raw_data_dir); "
                              f"checkpoints under {raw}/experiments/<slug>/runs/<run>/ckpt/; "
                              "reports and summaries in artifacts.\n", prompt)
            # The folder as the prompt spells it is the one the cycle's first close looks into.
            folder = Path(raw) / cycle
            folder.mkdir(parents=True)
            (folder / "scores.jsonl").write_text("{}\n")
            with mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_CONFIG_HOME": "",
                                              "COMPUTE_HOSTS_CONFIG": ""}):
                import artifact_producer
                outside = artifact_producer._read_outside_raw_data(
                    self.artifacts, SimpleNamespace(directory=self.artifacts / cycle, cycle_id="cyc_x"))
            self.assertEqual(outside.body["read_from"]["path"], str(folder))
            self.assertIn(b"scores.jsonl\t3\t", outside.listing)

    def test_prompt_changes_the_runtime_line_without_adding_one(self):
        base = {"AGENT_ARTIFACT_CYCLE_ID": "cyc_x", "AGENT_ARTIFACT_OUTPUT_DIR": "/a/artifacts",
                "AGENT_RUNTIME_DIR": "/p/.agent_runtime"}
        raw = "/d/_agent_raw/p"
        prompt = W.artifact_context_prompt({**base, "AGENT_RAW_DATA_DIR": raw})
        self.assertEqual(len(prompt.splitlines()), 5, prompt)
        self.assertIn("- runtime_dir: /p/.agent_runtime\n", prompt)
        rule = next(line for line in prompt.splitlines() if "raw_data_dir" in line)
        self.assertIn(raw, rule)
        for word in ("checkpoints", "raw results", "artifacts"):
            self.assertIn(word, rule)

    def test_without_a_raw_data_root_each_cycle_still_gets_its_own_folder(self):
        _write_hosts(self.home, None)
        runtime = self.runtime
        self.assertEqual(self.candidate(), runtime)
        lines = []
        for cycle in ("campaigns/2026-12_camp/2026-12-23_eval-A", "campaigns/2026-12_camp/2026-12-24_eval-B"):
            prompt = W.artifact_context_prompt({
                "AGENT_ARTIFACT_ROOT": str(self.artifacts), "AGENT_ARTIFACT_CYCLE_ID": "cyc_x",
                "AGENT_ARTIFACT_OUTPUT_DIR": str(self.artifacts / cycle / "artifacts"),
                "AGENT_RUNTIME_DIR": runtime, "AGENT_RAW_DATA_DIR": runtime,
                "AGENT_RAW_DATA_SOURCE": "not-configured"})
            self.assertEqual(len(prompt.splitlines()), 5, prompt)
            lines.append(prompt.splitlines()[3])
            self.assertEqual(lines[-1], (
                "- Put environments, caches, external checkouts kept for later work under runtime_dir; "
                f"{SCRATCH}; raw results under {runtime}/{cycle} (this cycle's folder); "
                f"checkpoints under {runtime}/experiments/<slug>/runs/<run>/ckpt/ (no raw_data_dir: not-configured; "
                "the close lists no raw files here, so write their paths in run.json); "
                "keep reports and provenance in artifacts."))
        self.assertNotEqual(*lines)

    def test_no_raw_value_says_so_in_the_runtime_line(self):
        def expected(why):
            return ("- artifact_cycle_id: cyc_x\n- artifact_output_dir: /a/artifacts\n"
                    "- runtime_dir: /p/.agent_runtime\n"
                    "- Put environments, caches, external checkouts kept for later work, checkpoints, raw results "
                    f"under runtime_dir (no raw_data_dir{why}); {SCRATCH}; keep reports and provenance in artifacts.\n"
                    "- Resolve relative artifact paths beneath artifact_output_dir; write links inside a document relative to that document.\n")
        base = {"AGENT_ARTIFACT_CYCLE_ID": "cyc_x", "AGENT_ARTIFACT_OUTPUT_DIR": "/a/artifacts",
                "AGENT_RUNTIME_DIR": "/p/.agent_runtime"}
        for extra in ({}, {"AGENT_RAW_DATA_DIR": ""}, {"AGENT_RAW_DATA_DIR": "/p/.agent_runtime"}):
            self.assertEqual(W.artifact_context_prompt({**base, **extra}), expected(""), extra)
            with_reason = W.artifact_context_prompt({**base, **extra, "AGENT_RAW_DATA_SOURCE": "root-unusable"})
            self.assertEqual(with_reason, expected(": root-unusable"), extra)
        # A separate folder keeps its line and the five-line shape whatever the reason says.
        separate = W.artifact_context_prompt({**base, "AGENT_RAW_DATA_DIR": "/d/_agent_raw/p",
                                              "AGENT_RAW_DATA_SOURCE": "configured"})
        self.assertEqual(len(separate.splitlines()), 5, separate)
        self.assertNotIn("no separate", separate)
        # No runtime dir: no runtime line at all, notice or not.
        no_runtime = W.artifact_context_prompt({"AGENT_ARTIFACT_CYCLE_ID": "cyc_x",
                                                "AGENT_ARTIFACT_OUTPUT_DIR": "/a/artifacts",
                                                "AGENT_RAW_DATA_SOURCE": "not-configured"})
        self.assertNotIn("runtime_dir", no_runtime)


class AssetsRawDataDirTest(unittest.TestCase):
    """A repository at `<home>/code/<repository>` beside `<home>/assets/` keeps its raw data in `<home>/assets/raw`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="raw-assets-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "home"
        self.data = self.base / "data"
        self.assets = self.base / "work/Speech/assets"
        for folder in (self.home, self.data, self.assets):
            folder.mkdir(parents=True)
        self.artifacts = _project(self.base / "work/Speech/code", "repo-a")
        self.env = {"HOME": str(self.home)}
        _write_hosts(self.home, f"raw_data_root: {self.data}")

    def found(self, artifacts=None, **kwargs):
        return W.raw_data_dir_resolution(artifacts or self.artifacts, "/runtime", self.env, **kwargs)

    def prepared(self, artifacts=None):
        import dispatch_wrapper_common as DWC
        return DWC.prepare_raw_data_root_with_source(str(artifacts or self.artifacts), "/runtime", self.env)

    def test_each_repository_of_a_project_gets_its_own_folder_below_assets(self):
        other = _project(self.base / "work/Speech/code", "repo-b")
        before = _tree(self.base)
        for artifacts, name in ((self.artifacts, "repo-a"), (other, "repo-b")):
            place = str(self.assets / "raw" / name)
            self.assertEqual(self.found(artifacts), (place, "configured"))
            self.assertEqual(self.found(artifacts, source_root=artifacts.parent.with_name(f"{name}-wt") / "x"),
                             (place, "configured"))
        self.assertEqual(_tree(self.base), before)                 # asking makes nothing
        self.assertEqual(self.prepared(), (str(self.assets / "raw/repo-a"), "configured"))
        self.assertEqual(_tree(self.assets), ["raw", "raw/repo-a"])
        self.assertEqual(self.found(), (str(self.assets / "raw/repo-a"), "configured"))
        self.assertEqual(_tree(self.data), [])

    def test_a_linked_name_and_linked_assets_lead_to_the_same_folder(self):
        alias = self.base / "alias"
        alias.symlink_to(self.artifacts.parent, target_is_directory=True)
        self.assertEqual(self.found(alias / ".agent_reports"), (str(self.assets / "raw/repo-a"), "configured"))
        disk = self.base / "disk"
        self.assets.rename(disk)
        self.assets.symlink_to(disk, target_is_directory=True)
        self.assertEqual(self.prepared(), (str(disk / "raw/repo-a"), "configured"))

    def test_every_other_layout_and_a_host_without_the_line_are_as_before(self):
        def kept(artifacts, name):
            self.assertEqual(self.found(artifacts), (str(self.data / name), "configured"))
        plain = _project(self.base / "work", "plain")
        kept(plain, "plain")
        (self.base / "work/assets").mkdir()                        # `assets` alone is not the layout
        kept(plain, "plain")
        kept(_project(self.base / "work/None/code", "repo-c"), "repo-c")     # no `assets/`
        (self.base / "work/None/assets").write_text("a file")
        kept(self.base / "work/None/code/repo-c/.agent_reports", "repo-c")
        (self.base / "work/Src/assets").mkdir(parents=True)
        kept(_project(self.base / "work/Src/src", "repo-d"), "repo-d")       # the holder is not `code`
        kept(_project(self.base / "work/Speech", "code"), "code")            # the repository itself is `code`
        for line, reason in ((None, "not-configured"), ("raw_data_root:", "not-configured"),
                             ("raw_data_root: relative", "setting-invalid")):
            _write_hosts(self.home, line)
            self.assertEqual(self.found(), ("/runtime", reason))
            self.assertEqual(self.prepared(), ("/runtime", reason))
        self.assertEqual(_tree(self.assets), [])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores mode bits")
    def test_assets_that_cannot_be_written_fall_back_and_say_so(self):
        self.assets.chmod(0o555)
        self.addCleanup(self.assets.chmod, 0o755)
        self.assertEqual(self.prepared(), ("/runtime", "root-unusable"))


class MadeRawDataDirTest(unittest.TestCase):
    """The project folder a launch made is removed at its close, only empty and only when unused."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="raw-made-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.data = self.base / "data"
        self.data.mkdir()
        self.artifacts = _project(self.base / "work")
        self.folder = self.data / "proj"
        self.jobs = self.base / "jobs.log"

    def prepare(self):
        return W.prepare_raw_data_dir(str(self.folder), str(self.base / "runtime"))

    def row(self, attempt, artifacts=None, made=True):
        fields = {"attempt_schema_version": 2, "dispatch_depth": 1, "transport": "headless",
                  "execution_surface": "registered-headless", "registered_worker": 1,
                  "fallback_hop": "same-harness-headless", "worker_type": "owner", "harness": "claude",
                  "attempt_id": attempt, "artifact_root": artifacts or self.artifacts, "launch_claimed": 0}
        if made:
            fields["raw_data_made"] = self.folder
        return "2026-12-29T00:00:00Z\topen\t/r\t/w\ts\t" + ",".join(f"{k}={v}" for k, v in fields.items())

    def register(self, *rows):
        self.jobs.write_text("".join(f"{row}\n" for row in rows), encoding="utf-8")

    def close(self, attempt):
        self.assertTrue(DC.close_attempt_row(self.jobs, attempt, "dead-fixture"))

    def test_the_folder_this_launch_made_is_removed_when_empty_and_made_again(self):
        W.RAW_DATA_DIRS_MADE.discard(str(self.folder))
        self.prepare()
        self.assertIn(str(self.folder), W.RAW_DATA_DIRS_MADE)
        for left in (".agents", ".aws", ".codex", ".git"):    # Codex leaves these empty where its sandbox may write
            (self.folder / left).mkdir()
        self.register(self.row("att-fixture-made"))
        self.close("att-fixture-made")
        self.assertFalse(self.folder.exists())
        self.prepare()                                   # a later turn of the work gets it again
        self.assertTrue(self.folder.is_dir())

    def test_every_close_of_an_attempt_row_removes_it(self):
        closers = {
            "conditional": lambda a: DC.close_attempt_row_if(self.jobs, a, "dead-fixture", lambda fields: True),
            "reconcile": lambda a: DC.reconcile_attempt_terminal(self.jobs, a, "dead-fixture") == "closed",
            "never-started": lambda a: DC.close_refused_chain_rows(
                self.jobs, [a], note="dead-fixture", reconcile_reason="fixture").cancelled == (a,),
        }
        for name, closer in closers.items():
            with self.subTest(closer=name):
                self.prepare()
                self.register(self.row(f"att-fixture-{name}"))
                self.assertTrue(closer(f"att-fixture-{name}"))
                self.assertFalse(self.folder.exists())

    def test_a_folder_with_content_or_from_before_this_launch_stays(self):
        for content in ("scores.jsonl", "experiments/run", ".git/objects"):
            self.prepare()
            (self.folder / ".codex").mkdir(exist_ok=True)
            (self.folder / content).mkdir(parents=True) if "/" in content else (self.folder / content).write_text("x")
            self.register(self.row("att-fixture-filled"))
            self.close("att-fixture-filled")
            self.assertTrue((self.folder / content).exists())
        W.RAW_DATA_DIRS_MADE.discard(str(self.folder))
        other = self.data / "before"
        other.mkdir()
        W.prepare_raw_data_dir(str(other), str(self.base / "runtime"))
        self.assertNotIn(str(other), W.RAW_DATA_DIRS_MADE)
        self.register(self.row("att-fixture-before", made=False))
        self.close("att-fixture-before")
        self.assertTrue(other.is_dir())

    def test_the_folder_stays_while_another_attempt_of_the_project_runs(self):
        alias = self.base / "alias"                      # the same project by a linked name
        alias.symlink_to(self.artifacts.parent, target_is_directory=True)
        self.prepare()
        self.register(self.row("att-fixture-first"),
                      self.row("att-fixture-second", alias / ".agent_reports", made=False))
        self.close("att-fixture-first")
        self.assertTrue(self.folder.is_dir())
        self.register(self.row("att-fixture-first"),     # another project's run does not hold it
                      self.row("att-fixture-other", _project(self.base / "work", "else"), made=False))
        self.close("att-fixture-first")
        self.assertFalse(self.folder.exists())

    def test_a_repeat_of_the_attempt_without_the_mark_is_the_same_attempt(self):
        # The second launcher of one attempt finds the folder there, so its row has no mark.
        self.register()
        first, again = (self.row("att-fixture-repeat", made=made).replace(",launch_claimed=0", "")
                        for made in (True, False))
        repeat = lambda: DC.claim_attempt_row(self.jobs, "att-fixture-repeat", again)  # as append_job claims
        self.assertTrue(DC.claim_attempt_row(self.jobs, "att-fixture-repeat", first))
        self.assertFalse(repeat())                                  # registered, not launched yet
        self.assertIn(f"raw_data_made={self.folder}", self.jobs.read_text(encoding="utf-8"))
        self.close("att-fixture-repeat")
        self.assertFalse(repeat())                                  # ended: still no identity conflict

    def test_two_attempts_ending_together_raise_nothing(self):
        attempts = ["att-fixture-one", "att-fixture-two"]
        self.prepare()
        self.register(*(self.row(attempt) for attempt in attempts))
        closed = []
        threads = [threading.Thread(target=lambda a=a: closed.append(
            DC.close_attempt_row(self.jobs, a, "dead-fixture"))) for a in attempts]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(closed, [True, True])
        self.assertFalse(self.folder.exists())
        self.register(self.row("att-fixture-one"))       # an already removed folder is nothing to report
        self.close("att-fixture-one")


class ComputeHostRawDataDirTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("raw_dir_compute_hosts", ROOT / "utilities" / "compute-hosts.py")
        self.hosts = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.hosts)

    def test_namespaced_run_sees_a_covered_value_at_the_launcher_path(self):
        host = {"ssh_host": "gpu-a", "path_namespace": {"/srv/shared": "/mnt/shared"}}
        value = "/srv/shared/data/_agent_raw/proj"
        self.assertEqual(self.hosts.run_raw_data_dir(host, value), value)
        self.assertEqual(self.hosts.run_raw_data_dir(host, "/srv/local/_agent_raw/proj"), "")
        self.assertEqual(self.hosts.run_raw_data_dir({"ssh_host": "gpu-b"}, value), value)
        self.assertEqual(self.hosts.run_raw_data_dir(host, ""), "")
        self.assertEqual(self.hosts.run_raw_data_dir(host, "relative"), "")

    def test_run_setup_never_hands_an_empty_value(self):
        host = {"ssh_host": "gpu-a", "path_namespace": {"/srv/shared": "/mnt/shared"}}
        runtime = "/srv/shared/p/.agent_runtime"
        line = self.hosts.raw_data_dir_setup(host, {"AGENT_RAW_DATA_DIR": "/srv/shared/d/proj",
                                                    "AGENT_RUNTIME_DIR": runtime})
        self.assertEqual(line, "export AGENT_RAW_DATA_DIR=/srv/shared/d/proj")
        # Outside the namespace, unset, or just the runtime dir: the key is unset, not ''.
        for env in ({"AGENT_RAW_DATA_DIR": "/elsewhere/proj", "AGENT_RUNTIME_DIR": runtime},
                    {}, {"AGENT_RAW_DATA_DIR": runtime, "AGENT_RUNTIME_DIR": runtime}):
            line = self.hosts.raw_data_dir_setup(host, env)
            self.assertEqual(line, "unset AGENT_RAW_DATA_DIR", env)
            self.assertNotIn("''", line)


class AdapterRawDataGrantTest(unittest.TestCase):
    """Each harness launch gets AGENT_RAW_DATA_DIR, the prompt value and a write
    grant for `<raw root>/<project>` only -- never the raw root or a sibling."""

    def setUp(self):
        import opencode_context_window
        from fixtures.opencode_native_context import launch_context
        native = mock.patch.object(opencode_context_window, "prepare_launch_context", side_effect=launch_context)
        native.start()
        self.addCleanup(native.stop)
        self.parent_procs = []
        self.saved_env = dict(os.environ)

    def tearDown(self):
        for proc in self.parent_procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        os.environ.clear()
        os.environ.update(self.saved_env)

    def seed_parent(self, jobs, repo, attempt, harness, sandbox):
        proc = subprocess.Popen(["sleep", "60"])
        self.parent_procs.append(proc)
        start = (Path("/proc") / str(proc.pid) / "stat").read_text().split()[21]
        jobs.write_text(
            f"2026-07-23T00:00:00Z\topen\t{repo}\t{repo}\towner\t"
            "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            f"fallback_hop=same-harness-headless,worker_type=owner,harness={harness},"
            f"runtime_sandbox={sandbox},"
            f"attempt_id={attempt},pid={proc.pid},pid_start={start}\n")

    def load_wrapper(self, harness):
        spec = importlib.util.spec_from_file_location(
            f"{harness}_raw_dir_fixture", ROOT / f"adapters/{harness}/bin/dispatch-headless.py")
        wrapper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wrapper)
        return wrapper

    def test_three_harnesses_grant_only_the_project_folder(self):
        import artifact_producer as AP
        import artifact_lifecycle as AL
        route_spec = importlib.util.spec_from_file_location("raw_dir_compose_route", ROOT / "utilities/capability-route.py")
        route_module = importlib.util.module_from_spec(route_spec)
        route_spec.loader.exec_module(route_module)
        from fixtures.opencode_native_context import launch_context
        sandboxes = {"claude": "adapter-default", "codex": "workspace-write", "opencode": "adapter-default"}
        for harness, configured in [(h, c) for h in ADAPTERS for c in ("data", "home", "assets", "assets-worktree", None)]:
            with self.subTest(harness=harness, configured=configured), \
                    tempfile.TemporaryDirectory(prefix="raw-grant-") as td:
                root = Path(td).resolve()
                in_assets = str(configured).startswith("assets")
                source = root / ("Speech/code/original" if in_assets else "original")
                source.mkdir(parents=True)
                artifact = source / ".agent_reports"
                artifact.mkdir()
                worktree = source
                if configured == "assets-worktree":            # the work runs in a copy of the repository
                    worktree = source.with_name("original-wt") / "job"
                    for command in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "base"],
                                    ["worktree", "add", "-q", "-b", "job", str(worktree)]):
                        subprocess.run(["git", "-C", str(source), "-c", "user.name=t", "-c", "user.email=t@example.com",
                                        *command], check=True, capture_output=True)
                jobs = root / "jobs.log"
                logs = root / "logs"
                fakebin = root / "bin"
                fakebin.mkdir()
                logs.mkdir()
                home = root / "home"
                home.mkdir()
                raw_root = (home if configured == "home" else root) / "data" / "_agent_raw"
                raw_root.mkdir(parents=True)
                (raw_root / "other-project").mkdir()
                if configured:
                    _write_hosts(home, f"raw_data_root: {raw_root}")
                expected_raw = raw_root / "original"
                if in_assets:
                    raw_root = root / "Speech/assets/raw"          # the first launch makes `raw`
                    raw_root.parent.mkdir()
                    expected_raw = raw_root / "original"
                attempt = fixture_processes.unique_attempt_id(f"att-parent-raw-{harness}")
                child_attempt = fixture_processes.unique_attempt_id(f"att-child-raw-{harness}")
                sandbox = sandboxes[harness]
                evidence_rows = [{
                    "parent_harness": child, "parent_transport": "headless",
                    "parent_sandbox": sandboxes[child], "child_harness": child,
                    "launch_authority": "conductor", "status": "supported",
                    "probe_source": f"{child}-runtime-fixture", "probe_time": "2026-10-24T00:00:00Z",
                    "failure_class": "", "checked_worktree": str(worktree),
                    "failure_scope": "none", "codex_command": "ok" if child == "codex" else "not-applicable",
                    "retry_on_isolated_worktree": 0,
                } for child in ADAPTERS]
                base_env = {"PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", ""), "HOME": str(home),
                            "AGENT_HOME": str(ROOT), "AGENT_ARTIFACT_ROOT": str(artifact),
                            "AGENT_DISPATCH_JOBS": str(jobs), "OPENCODE_CONFIG_CONTENT": "{}",
                            "XDG_STATE_HOME": str(root / "xdg"),
                            # A non-Git launch makes its worker temp folder below TMPDIR.
                            "TMPDIR": str(root)}
                with mock.patch.dict(os.environ, {**base_env, "AGENT_DISPATCH_ATTEMPT_ID": attempt}, clear=True):
                    route = route_module.compose_route(
                        capability="autopilot-code", capability_mode="dev", shape="staged", graph="plan",
                        slug="raw-dir-fixture", cwd=worktree, artifact_root=artifact, unassigned=True,
                        children=list(ADAPTERS), parent_harness=harness,
                        dispatch_evidence={"tuples": evidence_rows, "native_subagent": []})
                AP.activate(artifact, repository_id="repo_" + "a" * 32, artifact_root_id="root_" + "b" * 32,
                            w7={"campaign_id": "camp_" + "c" * 32})
                route_binding = AL.admit_runtime_route(artifact, route)
                route_path = Path(route_binding.route_file)
                node = next(row for row in route["nodes"] if row["id"] == "plan")
                digest = hashlib.sha256(str(artifact.resolve()).encode("utf-8")).hexdigest()
                expected_runtime = root / "xdg" / "hearting" / "dispatch" / "project-runtimes" / digest
                if worktree != source:
                    expected_runtime = source / ".agent_runtime"
                with mock.patch.dict(os.environ, {**base_env, "AGENT_DISPATCH_ATTEMPT_ID": attempt}, clear=True):
                    producer_env = AP.prepare_route_artifact_env(route_path, start=True, jobs=jobs)
                if not configured:
                    expected_raw = expected_runtime
                # The main session's producer environment carries the same value.
                self.assertEqual(producer_env["AGENT_RAW_DATA_DIR"], str(expected_raw))

                fake = fakebin / harness
                child_record = f"child-{harness}.json"
                fake.write_text(
                    "#!/usr/bin/env python3\nimport json,os,sys\nfrom pathlib import Path\n"
                    "args=sys.argv[1:]\n"
                    "if args==['--version']:\n print('2.0.32'); raise SystemExit(0)\n"
                    f"record=Path(os.environ['AGENT_RUNTIME_DIR'])/'{child_record}'\n"
                    "record.write_text(json.dumps({'argv':args,'env':dict(os.environ),"
                    "'raw_dir':os.path.isdir(os.environ['AGENT_RAW_DATA_DIR'])}),encoding='utf-8')\n"
                    "if args[:1]==['run']:\n"
                    " print(json.dumps({'type':'text','sessionID':'ses_fixture','part':{'text':'ok'}}))\n"
                    " print(json.dumps({'type':'step_finish','sessionID':'ses_fixture','part':{'reason':'stop'}}))\n",
                    encoding="utf-8")
                fake.chmod(0o755)
                self.seed_parent(jobs, worktree, attempt, harness, sandbox)
                wrapper = self.load_wrapper(harness)
                argv = ["dispatch-headless.py", "--start", "--worktree", str(worktree),
                        "--slug", f"raw-dir-{harness}",
                        "--capability", route["capability"], "--capability-mode", route["capability_mode"],
                        "--intensity", route["effective_intensity"], "--dispatch-depth", "2",
                        "--worker-type", "stage", "--worker-mode", node["unit"], "--worker-role", "code-plan",
                        "--assigned-contract", node["completion_gate"], "--owner", "autopilot-code",
                        "--owner-harness", harness, "--unit", node["unit"], "--parent", "owner",
                        "--jobs", str(jobs), "--log-dir", str(logs),
                        "--attempt-id", child_attempt,
                        "--parent-attempt-id", attempt, "--parent-harness", harness, "--parent-transport", "headless",
                        "--parent-sandbox", sandbox, "--launch-authority", "conductor",
                        "--nested-eligibility", "supported", "--eligibility-source", f"{harness}-fixture",
                        "--fallback-ordinal", "1", "--route-file", str(route_path), "--route-id", route["route_id"],
                        "--route-hash", route["route_hash"], "--route-node", node["id"],
                        "--registry-digest", route["registry_digest"], "--write-scope", ";".join(node["write_scope"]),
                        "--model-role", node["role"], "--model-profile", node["model_profile"],
                        "--launch-lifecycle", "foreground-scoped", "--foreground-timeout", "20",
                        "--prompt-text", "raw data dir child fixture", "--qa", "standard"]
                runtime_env = {**base_env, **producer_env,
                               "AGENT_DISPATCH_ATTEMPT_ID": attempt, "AGENT_DISPATCH_CHILD": "1",
                               "AGENT_ROUTE_FILE": str(route_path), "AGENT_ROUTE_ID": route["route_id"],
                               "AGENT_ROUTE_HASH": route["route_hash"]}
                patches = [mock.patch.dict(os.environ, runtime_env, clear=True)]
                opencode_configs = []
                if harness == "opencode":
                    patches.append(mock.patch.object(wrapper.opencode_context, "prepare_launch_context",
                                                     side_effect=launch_context))
                    real_builder = wrapper.scoped_external_directory_config

                    def capture(*call_args, _real=real_builder, **call_kwargs):
                        raw = _real(*call_args, **call_kwargs)
                        opencode_configs.append(raw)
                        return raw
                    patches.append(mock.patch.object(wrapper, "scoped_external_directory_config", side_effect=capture))
                if hasattr(wrapper, "check_runtime_projection"):
                    patches.append(mock.patch.object(wrapper, "check_runtime_projection", return_value=0))
                if harness == "codex":
                    patches.append(mock.patch.object(wrapper, "codex_app_server_available", return_value=False))
                if hasattr(wrapper, "launch_summary_owner"):
                    patches.append(mock.patch.object(wrapper, "launch_summary_owner",
                                                     return_value={"summary_owner": "test-fixture"}))
                stream = io.StringIO()
                for patcher in patches:
                    patcher.start()
                try:
                    with redirect_stdout(stream):
                        result = wrapper.main(argv)
                finally:
                    for patcher in reversed(patches):
                        patcher.stop()
                output = stream.getvalue()
                self.assertEqual(result, 0, output)
                capture_path = expected_runtime / child_record
                self.assertTrue(capture_path.is_file(), output)
                child = json.loads(capture_path.read_text(encoding="utf-8"))
                self.assertEqual(child["env"].get("AGENT_RAW_DATA_DIR"), str(expected_raw))
                self.assertEqual(child["env"].get("AGENT_RUNTIME_DIR"), str(expected_runtime))
                prompt_path = next((line.split("=", 1)[1] for line in output.splitlines()
                                    if line.startswith("prompt_file=")), None)
                self.assertTrue(prompt_path and Path(prompt_path).is_file(), output)
                prompt = Path(prompt_path).read_text(encoding="utf-8")
                receipt = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
                self.assertEqual(receipt.get("raw_data_dir"), str(expected_raw), output)
                if configured:
                    self.assertEqual(receipt.get("raw_data_source"), "configured", output)
                    # Every harness's first message holds the two whole paths, ready to copy.
                    cycle = Path(producer_env["AGENT_ARTIFACT_CYCLE_DIR"]).relative_to(artifact)
                    self.assertIn(f"; raw results under {expected_raw}/{cycle} (this cycle's folder in raw_data_dir); "
                                  f"checkpoints under {expected_raw}/experiments/<slug>/runs/<run>/ckpt/; ", prompt)
                    self.assertRegex(f"{expected_raw}/{cycle}", r"^/[A-Za-z0-9._/-]+$")
                    self.assertNotIn("no raw_data_dir", prompt)
                else:
                    self.assertEqual(receipt.get("raw_data_source"), "not-configured", output)
                    cycle = Path(producer_env["AGENT_ARTIFACT_CYCLE_DIR"]).relative_to(artifact)
                    self.assertIn(f"; raw results under {expected_runtime}/{cycle} (this cycle's folder); "
                                  f"checkpoints under {expected_runtime}/experiments/<slug>/runs/<run>/ckpt/ "
                                  "(no raw_data_dir: not-configured; ", prompt)
                    self.assertNotIn("this cycle's folder in raw_data_dir", prompt)
                    # The child never sees the reason: it would recompute a false one.
                    self.assertNotIn("AGENT_RAW_DATA_SOURCE", child["env"])
                self.assertTrue(child["raw_dir"])  # it was there for the worker; its row's close may have removed it
                if not configured:
                    continue  # no raw grant exists beyond the runtime dir
                if harness == "opencode":
                    texts = opencode_configs
                else:
                    texts = [json.dumps(child["argv"])]
                    granted = [child["argv"][i + 1] for i, flag in enumerate(child["argv"][:-1])
                               if flag in ("--add-dir", "--writable-root")]
                    self.assertIn(str(expected_raw), granted, child["argv"])
                    self.assertNotIn(str(raw_root), granted, child["argv"])
                self.assertTrue(any(str(expected_raw) in text for text in texts), texts)
                for text in texts:
                    for suffix in re.findall(re.escape(str(raw_root)) + r'([^"]*)"', text):
                        self.assertTrue(suffix == "/original" or suffix.startswith("/original/"),
                                        (suffix, text[:400]))
                # The launch made the folder, its row says so, and the row's close removes it empty: a child that ran
                # out of its time on a busy machine is closed already, any other one is closed here.
                self.assertIn(f",raw_data_made={expected_raw},", jobs.read_text(encoding="utf-8"))
                with mock.patch.dict(os.environ, base_env, clear=True):
                    DC.close_attempt_row(jobs, child_attempt, "dead-fixture")
                self.assertFalse(expected_raw.exists())


if __name__ == "__main__":
    unittest.main()
