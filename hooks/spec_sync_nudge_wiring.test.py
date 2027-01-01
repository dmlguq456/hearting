#!/usr/bin/env python3
"""End-to-end wiring checks for the shared spec-sync nudge."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "hooks" / "spec-sync-nudge.sh"
BRIDGE = ROOT / "adapters" / "codex" / "hooks" / "posttooluse-spec-sync.py"
NODE = shutil.which("node")
BASELINE = "6040880f02cc904ef18b81e9c493dbe5ddf33ff5"
PATCH = "*** Begin Patch Patch\n*** Update File: source.py\n@@\n-epoch = 30\n+epoch = 50\n*** End Patch\n"
EXPECTED = "spec/prd.md:2  «epoch = 30»"


def run(command, *, cwd=None, env=None, input=None, timeout=20):
    return subprocess.run(command, cwd=cwd, env=env, input=input, text=True,
                          capture_output=True, timeout=timeout)


def clean_env(home: Path, **updates):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("AGENT_ARTIFACT_", "AGENT_ROUTE_", "AGENT_OWNER_ROUTE_")):
            env.pop(key, None)
    for key in ("AGENT_ROUTE_FILE", "AGENT_ROUTE_ID", "AGENT_ROUTE_NODE", "AGENT_DISPATCH_CHILD",
                "AGENT_DISPATCH_DEPTH", "AGENT_SESSION_ROLE", "OPENCODE_DISPATCH_SLUG"):
        env.pop(key, None)
    env.update({"AGENT_HOME": str(ROOT), "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_DATA_HOME": str(home / ".data"), "XDG_STATE_HOME": str(home / ".state")})
    env.update({key: str(value) for key, value in updates.items()})
    return env


def make_linked_fixture(base: Path):
    primary = base / "primary"
    linked = base / "linked-checkout"
    (primary / ".agent_reports" / "spec").mkdir(parents=True)
    (primary / "source.py").write_text("epoch = 30\n", encoding="utf-8")
    (primary / ".agent_reports/spec/pipeline_state.yaml").write_text("mode: [code]\n", encoding="utf-8")
    (primary / ".agent_reports/spec/prd.md").write_text(
        "# Canonical\n- CANONICAL_ONLY epoch = 30 and a_postedit_spec_sync\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(primary)], check=True)
    subprocess.run(["git", "-C", str(primary), "config", "user.name", "Fixture"], check=True)
    subprocess.run(["git", "-C", str(primary), "config", "user.email", "fixture@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(primary), "add", "."], check=True)
    subprocess.run(["git", "-C", str(primary), "commit", "-qm", "fixture"], check=True)
    subprocess.run(["git", "-C", str(primary), "worktree", "add", "--detach", str(linked), "HEAD"], check=True)
    (primary / ".agent_reports/spec/prd.md").write_text(
        "# Canonical\n- CANONICAL_ONLY epoch = 30 and a_postedit_spec_sync\n", encoding="utf-8")
    (linked / ".agent_reports/spec/prd.md").write_text(
        "# Shadow\n- SHADOW_ONLY epoch = 30 and a_postedit_spec_sync\n", encoding="utf-8")
    (linked / "source.py").write_text("epoch = 50\n", encoding="utf-8")
    tracked = subprocess.run(["git", "-C", str(linked), "ls-files", ".agent_reports/spec/prd.md"],
                             check=True, text=True, capture_output=True).stdout.strip()
    assert tracked == ".agent_reports/spec/prd.md"
    assert (primary / ".agent_reports/spec/prd.md").read_text() != (linked / tracked).read_text()
    return primary, linked


def payload(tool_input, *, cwd, tool_name="edit"):
    return json.dumps({"hook_event_name": "PostToolUse", "tool_name": tool_name,
                       "tool_input": tool_input, "cwd": str(cwd)})


def instrumented_hook(base: Path, root: Path, *, resolver: str, reader: str, agent_home: str = ""):
    hook_dir = base / "instrumented" / "hooks"
    utilities = base / "instrumented" / "utilities"
    hook_dir.mkdir(parents=True)
    utilities.mkdir(parents=True)
    shutil.copy2(HOOK, hook_dir / HOOK.name)
    (utilities / "artifact-root.sh").write_text(resolver, encoding="utf-8")
    (utilities / "artifact_reader.py").write_text(reader, encoding="utf-8")
    if agent_home:
        (utilities / "agent-home.sh").write_text(agent_home, encoding="utf-8")
        (utilities / "agent-home.sh").chmod(0o755)
    (utilities / "artifact-root.sh").chmod(0o755)
    return hook_dir / HOOK.name


class SpecSyncNudgeWiringTest(unittest.TestCase):
    def test_linked_worktree_native_payloads_resolve_identical_canonical_lines(self):
        with tempfile.TemporaryDirectory(prefix="spec-sync-wiring-") as raw:
            base = Path(raw)
            _, linked = make_linked_fixture(base)
            env = clean_env(base / "home")
            inputs = [
                ("Claude Edit", {"file_path": "source.py", "old_string": "epoch = 30", "new_string": "epoch = 50"}),
                ("Claude MultiEdit", {"edits": [{"file_path": "source.py", "old_string": "epoch = 30", "new_string": "epoch = 50"}]}),
                ("Codex command patch", {"command": ["apply_patch", PATCH]}),
                ("Codex input patch", {"input": PATCH}),
                ("OpenCode edit", {"filePath": "source.py", "oldString": "epoch = 30", "newString": "epoch = 50"}),
                ("OpenCode patch", {"patchText": PATCH}),
            ]
            outputs = []
            for label, tool_input in inputs:
                result = run(["bash", str(HOOK)], cwd=linked, env=env,
                             input=payload(tool_input, cwd=linked))
                self.assertEqual(result.returncode, 0, label + result.stderr)
                data = json.loads(result.stdout)
                body = data["hookSpecificOutput"]["additionalContext"]
                self.assertIn("CANONICAL_ONLY", body, label)
                self.assertIn(EXPECTED, body, label)
                self.assertNotIn("SHADOW_ONLY", body, label)
                outputs.append(body)
            self.assertTrue(all(body == outputs[0] for body in outputs), outputs)

            for tool_input in (inputs[1][1], inputs[2][1]):
                result = run(["python3", str(BRIDGE)], cwd=linked, env=env,
                             input=payload(tool_input, cwd=linked, tool_name="apply_patch"))
                self.assertEqual(result.returncode, 0, result.stderr)
                decoded = json.JSONDecoder().raw_decode(result.stdout)
                self.assertEqual(result.stdout[decoded[1]:].strip(), "")
                data = decoded[0]
                self.assertEqual(data["hookSpecificOutput"]["hookEventName"], "PostToolUse")
                self.assertIsInstance(data["hookSpecificOutput"]["additionalContext"], str)
                self.assertEqual(data["hookSpecificOutput"]["additionalContext"], outputs[0])
                self.assertEqual(result.stderr, "")

            launched = run(["sh", str(ROOT / "adapters/codex/hooks/run-hook.sh"), "posttooluse-spec-sync.py"],
                           cwd=linked, env=env, input=payload(inputs[1][1], cwd=linked, tool_name="apply_patch"))
            self.assertEqual(launched.returncode, 0, launched.stderr)
            self.assertEqual(json.loads(launched.stdout), json.loads(run(
                ["python3", str(BRIDGE)], cwd=linked, env=env,
                input=payload(inputs[1][1], cwd=linked, tool_name="apply_patch")).stdout))

    def test_real_opencode_plugin_appends_shared_context_for_edits_and_workers(self):
        if not NODE:
            self.skipTest("node is unavailable")
        with tempfile.TemporaryDirectory(prefix="spec-sync-opencode-") as raw:
            base = Path(raw)
            _, linked = make_linked_fixture(base)
            script = r'''import assert from "node:assert/strict";
import childProcess from "node:child_process";
import { syncBuiltinESMExports } from "node:module";
import { pathToFileURL } from "node:url";
childProcess.spawnSync = (command, args, options = {}) => {
  return { status: 0, stdout: "", stderr: "" };
};
syncBuiltinESMExports();
const { AgentHarnessGuards } = await import(pathToFileURL(process.env.PLUGIN_PATH));
const ctx = { directory: process.env.FIXTURE_CWD, worktree: process.env.FIXTURE_CWD, client: {} };
const hooks = await AgentHarnessGuards(ctx, { initialize: false });
for (const [tool, args] of [["edit", { filePath: "source.py", oldString: "epoch = 30", newString: "epoch = 50" }],
  ["apply_patch", { patchText: process.env.PATCH_TEXT }]]) {
  const output = { output: "TOOL-OUTPUT", metadata: {} };
  await hooks["tool.execute.after"]({ tool, args, sessionID: "fixture-session" }, output);
  assert.ok(output.output.startsWith("TOOL-OUTPUT\n"), JSON.stringify(output.output));
  assert.ok(output.output.includes("CANONICAL_ONLY"));
  assert.ok(output.output.includes("epoch = 30"));
  assert.ok(!output.output.includes("SHADOW_ONLY"));
  assert.equal(output.output.split("Spec synchronization nudge").length - 1, 1);
}
hooks.dispose?.({ silent: true });
'''
            for worker_env in ({}, {"AGENT_SESSION_ROLE": "worker", "AGENT_DISPATCH_CHILD": "1",
                                  "AGENT_DISPATCH_DEPTH": "2"}):
                env = clean_env(base / "home", PLUGIN_PATH=ROOT / "adapters/opencode/plugins/hearting-guards.js",
                                FIXTURE_CWD=linked, PATCH_TEXT=PATCH, **worker_env)
                result = run([NODE, "--input-type=module", "-e", script], cwd=ROOT, env=env, timeout=45)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_opencode_v2_returns_context_in_the_native_tool_result(self):
        if not NODE:
            self.skipTest("node is unavailable")
        with tempfile.TemporaryDirectory(prefix="spec-sync-v2-") as raw:
            base = Path(raw)
            _, linked = make_linked_fixture(base)
            script = r'''import assert from "node:assert/strict";
import childProcess from "node:child_process";
import { syncBuiltinESMExports } from "node:module";
import { pathToFileURL } from "node:url";
childProcess.spawnSync = () => ({ status: 0, stdout: "", stderr: "" });
syncBuiltinESMExports();
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default;
const hooks = new Map();
const ctx = {
  location: { directory: process.env.FIXTURE_CWD },
  session: {
    get: async ({ sessionID }) => ({ id: sessionID,
      title: sessionID === "worker" ? "hearting-worker-att-fixture" : "Main work" }),
    hook: async (name, fn) => hooks.set("session." + name, fn),
  },
  tool: { hook: async (name, fn) => hooks.set("tool." + name, fn) },
  shell: { hook: async () => {} },
  permission: { hook: async () => {} },
  event: { subscribe: async function* ({ signal }) {
    await new Promise(resolve => signal.addEventListener("abort", resolve, { once: true }));
  } },
};
const cleanup = await plugin.setup(ctx);
try {
  for (const sessionID of ["main", "worker"]) {
    for (const [tool, input] of [
      ["edit", { filePath: "source.py", oldString: "epoch = 30", newString: "epoch = 50" }],
      ["apply_patch", { patchText: process.env.PATCH_TEXT }],
    ]) {
      const original = { content: [{ type: "text", text: "TOOL-OUTPUT" },
        { type: "image", data: "preserve-image", mimeType: "image/png" }],
        metadata: { unchanged: true }, title: "original title" };
      const event = { sessionID, tool, input, status: "completed", result: original };
      await hooks.get("tool.execute.after")(event);
      assert.deepEqual(event.result.content.slice(0, 2), original.content);
      assert.deepEqual(event.result.metadata, original.metadata);
      assert.equal(event.result.title, original.title);
      const context = event.result.content.slice(2).map(part => part.text || "").join("\n");
      assert.ok(context.includes("CANONICAL_ONLY"), `${sessionID}/${tool}: ${JSON.stringify(event)}`);
      assert.ok(!context.includes("SHADOW_ONLY"));
      assert.equal(context.split("Spec synchronization nudge").length - 1, 1);
      const failure = { sessionID, tool, input, status: "error", error: { message: "edit failed" } };
      const before = JSON.stringify(failure);
      await hooks.get("tool.execute.after")(failure);
      assert.equal(JSON.stringify(failure), before, "failed tool result must remain unchanged");
    }
  }
} finally { await cleanup(); }
'''
            env = clean_env(base / "home", PLUGIN_PATH=ROOT / "adapters/opencode/plugins/hearting-guards.js",
                            FIXTURE_CWD=linked, PATCH_TEXT=PATCH)
            result = run([NODE, "--input-type=module", "-e", script], cwd=ROOT, env=env, timeout=45)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_noise_filter_caps_fail_open_and_reader_priority(self):
        with tempfile.TemporaryDirectory(prefix="spec-sync-noise-") as raw:
            base = Path(raw)
            primary, linked = make_linked_fixture(base)
            env = clean_env(base / "home")
            source = linked / "source.py"
            source.write_text("epoch = 50\nnoise_probe = True\n", encoding="utf-8")
            noise = run(["bash", str(HOOK)], cwd=linked, env=env,
                        input=payload({"file_path": "source.py", "old_string": "noise_probe", "new_string": "gone"}, cwd=linked))
            self.assertEqual(noise.returncode, 0)
            self.assertEqual(noise.stdout, "")
            capped_env = {**env, "SPEC_SYNC_HITS": "1", "SPEC_SYNC_TOKENS": "1"}
            capped = run(["bash", str(HOOK), "--format", "text"], cwd=linked, env=capped_env,
                         input=payload({"file_path": "source.py", "old_string": "epoch = 30 SD-31", "new_string": "epoch = 50 SD-32"}, cwd=linked))
            self.assertEqual(capped.returncode, 0)
            self.assertLessEqual(capped.stdout.count("  spec/"), 1)
            zero = run(["bash", str(HOOK), "--format", "text"], cwd=linked,
                       env={**env, "SPEC_SYNC_HITS": "0"},
                       input=payload({"file_path": "source.py", "old_string": "epoch = 30", "new_string": "epoch = 50"}, cwd=linked))
            self.assertEqual(zero.stdout, "")
            failed = run(["bash", str(HOOK)], cwd=linked, env={**env, "SPEC_SYNC_NUDGE": "1"}, input="{")
            self.assertEqual((failed.returncode, failed.stdout, failed.stderr), (0, "", ""))

            shared = primary / ".agent_reports/shared/spec/ref_fixture/revisions/rrev_fixture"
            shared.mkdir(parents=True)
            (shared / "prd.md").write_text("# Shared\n- SHARED_ONLY epoch = 30\n", encoding="utf-8")
            resolved = run(["python3", str(ROOT / "utilities/artifact_reader.py"), "spec-dir",
                            "--artifact-root", str(primary / ".agent_reports")], cwd=ROOT, env=env)
            self.assertEqual(json.loads(resolved.stdout)["path"], str(shared))
            shared_hit = run(["bash", str(HOOK), "--format", "text"], cwd=linked,
                             env={**env, "AGENT_ARTIFACT_ROOT": str(primary / ".agent_reports")},
                             input=payload({"file_path": "source.py", "old_string": "epoch = 30", "new_string": "epoch = 50"}, cwd=linked))
            self.assertIn("SHARED_ONLY", shared_hit.stdout)
            self.assertNotIn("CANONICAL_ONLY", shared_hit.stdout)
            # Add a separate open-cycle tree; reader selection remains the sole authority.
            cycle = base / "cycle"
            cycle_spec = cycle / "artifacts/spec"
            cycle_spec.mkdir(parents=True)
            (cycle_spec / "prd.md").write_text("# Cycle\n- CYCLE_ONLY epoch = 30\n", encoding="utf-8")
            resolved_cycle = run(["python3", str(ROOT / "utilities/artifact_reader.py"), "spec-dir",
                                  "--artifact-root", str(primary / ".agent_reports"), "--cycle-dir", str(cycle)], cwd=ROOT, env=env)
            self.assertEqual(json.loads(resolved_cycle.stdout)["path"], str(cycle_spec))
            cycle_hit = run(["bash", str(HOOK), "--format", "text"], cwd=linked,
                            env={**env, "AGENT_ARTIFACT_ROOT": str(primary / ".agent_reports"),
                                 "AGENT_ARTIFACT_CYCLE_DIR": str(cycle)},
                            input=payload({"file_path": "source.py", "old_string": "epoch = 30", "new_string": "epoch = 50"}, cwd=linked))
            self.assertIn("CYCLE_ONLY", cycle_hit.stdout)
            self.assertNotIn("SHARED_ONLY", cycle_hit.stdout)

    def test_failed_reader_never_falls_back_to_legacy_spec(self):
        for reader_body in ("import sys\nsys.exit(7)\n", "print('{not-json')\n"):
            with self.subTest(reader=reader_body), tempfile.TemporaryDirectory(prefix="spec-sync-reader-fail-") as raw:
                base = Path(raw)
                root = base / "legacy-root"
                legacy = root / "spec"
                legacy.mkdir(parents=True)
                (legacy / "prd.md").write_text("# Legacy\n- epoch = 30\n", encoding="utf-8")
                source = base / "source.py"
                source.write_text("epoch = 50\n", encoding="utf-8")
                resolver = "#!/bin/sh\nprintf '%s\\n' \"$FIXTURE_ARTIFACT_ROOT\"\n"
                hook = instrumented_hook(base, root, resolver=resolver, reader=reader_body)
                env = clean_env(base / "home", FIXTURE_ARTIFACT_ROOT=root)
                result = run(["bash", str(hook), "--format", "text"], cwd=base, env=env,
                             input=payload({"file_path": str(source), "old_string": "epoch = 30",
                                            "new_string": "epoch = 50"}, cwd=base))
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_no_candidates_launch_no_helper_subprocesses(self):
        with tempfile.TemporaryDirectory(prefix="spec-sync-no-subprocess-") as raw:
            base = Path(raw)
            root = base / "root"
            calls = base / "calls"
            source = base / "source.py"
            source.write_text("noise_probe = True\n", encoding="utf-8")
            resolver = "#!/bin/sh\necho resolver >> \"$FIXTURE_CALLS\"\nprintf '%s\\n' \"$FIXTURE_ARTIFACT_ROOT\"\n"
            reader = "from pathlib import Path\nimport os\nPath(os.environ['FIXTURE_CALLS']).write_text('reader\\n', encoding='utf-8')\n"
            agent_home = "#!/bin/sh\necho agent-home >> \"$FIXTURE_CALLS\"\n"
            hook = instrumented_hook(base, root, resolver=resolver, reader=reader, agent_home=agent_home)
            env = clean_env(base / "home", FIXTURE_ARTIFACT_ROOT=root, FIXTURE_CALLS=calls)
            result = run(["bash", str(hook), "--format", "text"], cwd=base, env=env,
                         input=payload({"file_path": str(source), "old_string": "noise_probe",
                                        "new_string": "noise_probe"}, cwd=base))
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
            self.assertFalse(calls.exists())

    def test_deadline_bounds_lookup_and_returns_silently(self):
        with tempfile.TemporaryDirectory(prefix="spec-sync-deadline-") as raw:
            base = Path(raw)
            root = base / "root"
            calls = base / "calls"
            source = base / "source.py"
            source.write_text("epoch = 50\n", encoding="utf-8")
            resolver = "#!/bin/sh\necho resolver >> \"$FIXTURE_CALLS\"\nsleep 2\nprintf '%s\\n' \"$FIXTURE_ARTIFACT_ROOT\"\n"
            reader = "from pathlib import Path\nimport os\nPath(os.environ['FIXTURE_CALLS']).write_text('reader\\n', encoding='utf-8')\n"
            hook = instrumented_hook(base, root, resolver=resolver, reader=reader)
            env = clean_env(base / "home", FIXTURE_ARTIFACT_ROOT=root, FIXTURE_CALLS=calls,
                            SPEC_SYNC_DEADLINE_MS="100")
            started = time.monotonic()
            result = run(["bash", str(hook), "--format", "text"], cwd=base, env=env,
                         input=payload({"file_path": str(source), "old_string": "epoch = 30",
                                        "new_string": "epoch = 50"}, cwd=base), timeout=3)
            elapsed = time.monotonic() - started
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
            self.assertLess(elapsed, 1.0, f"deadline did not bound resolver: {elapsed:.3f}s")
            self.assertEqual(calls.read_text(encoding="utf-8").splitlines(), ["resolver"])

    def test_slow_reader_with_multiple_files_and_candidates_obeys_aggregate_deadline(self):
        with tempfile.TemporaryDirectory(prefix="spec-sync-reader-deadline-") as raw:
            base = Path(raw)
            root = base / "root"
            spec = root / "spec"
            spec.mkdir(parents=True)
            (spec / "prd.md").write_text("# Spec\n- epoch = 30 and a_postedit_spec_sync\n", encoding="utf-8")
            source_a = base / "source-a.py"
            source_b = base / "source-b.py"
            source_a.write_text("epoch = 50\n", encoding="utf-8")
            source_b.write_text("value = True\n", encoding="utf-8")
            calls = base / "calls"
            resolver = "#!/bin/sh\nprintf '%s\\n' \"$FIXTURE_ARTIFACT_ROOT\"\n"
            reader = ("import json, os, time\nfrom pathlib import Path\n"
                      "with Path(os.environ['FIXTURE_CALLS']).open('a', encoding='utf-8') as f: f.write('reader\\n')\n"
                      "time.sleep(2)\nprint(json.dumps({'path': os.path.join(os.environ['FIXTURE_ARTIFACT_ROOT'], 'spec')}))\n")
            hook = instrumented_hook(base, root, resolver=resolver, reader=reader)
            env = clean_env(base / "home", FIXTURE_ARTIFACT_ROOT=root, FIXTURE_CALLS=calls,
                            SPEC_SYNC_DEADLINE_MS="120")
            started = time.monotonic()
            result = run(["bash", str(hook), "--format", "text"], cwd=base, env=env,
                         input=payload({"edits": [
                             {"file_path": str(source_a), "old_string": "epoch = 30", "new_string": "epoch = 50"},
                             {"file_path": str(source_b), "old_string": "a_postedit_spec_sync", "new_string": "removed_identifier"},
                         ]}, cwd=base), timeout=3)
            elapsed = time.monotonic() - started
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
            self.assertLess(elapsed, 1.0, f"slow reader escaped aggregate deadline: {elapsed:.3f}s")
            self.assertEqual(calls.read_text(encoding="utf-8").splitlines(), ["reader"])

    def test_deadline_override_is_clamped_without_waiting_for_timeout(self):
        source = HOOK.read_text(encoding="utf-8")
        embedded = source.split("NUDGE_PY=$(cat <<'PY'\n", 1)[1].split("\nPY\n)", 1)[0]
        namespace = {"__name__": "spec_sync_deadline_contract"}
        exec(embedded.split("def main():", 1)[0], namespace)
        with mock.patch.dict(os.environ, {"SPEC_SYNC_DEADLINE_MS": "9000"}):
            self.assertEqual(namespace["deadline_ms"](), 6000)

    def test_patch_move_destination_and_add_delete_blocks(self):
        with tempfile.TemporaryDirectory(prefix="spec-sync-patch-blocks-") as raw:
            base = Path(raw)
            primary, linked = make_linked_fixture(base)
            canonical_spec = primary / ".agent_reports/spec/prd.md"
            canonical_spec.write_text(canonical_spec.read_text(encoding="utf-8") +
                                     "\n- ADD_ONLY = True\n- DELETE_ONLY = True\n", encoding="utf-8")
            (linked / "destination.py").write_text("epoch = 30\n", encoding="utf-8")
            patch = ("*** Begin Patch\n"
                     "*** Update File: old-name.py\n*** Move to: destination.py\n"
                     "@@\n-epoch = 30\n+epoch = 50\n"
                     "*** Add File: added.py\n@@\n+ADD_ONLY = True\n"
                     "*** Delete File: deleted.py\n@@\n-DELETE_ONLY = True\n"
                     "*** End Patch\n")
            result = run(["bash", str(HOOK), "--format", "text"], cwd=linked,
                         env=clean_env(base / "home"),
                         input=payload({"patchText": patch}, cwd=linked, tool_name="apply_patch"))
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_old_payload_removing_postedit_spec_identifier_is_detected(self):
        with tempfile.TemporaryDirectory(prefix="spec-sync-postedit-signal-") as raw:
            base = Path(raw)
            _, linked = make_linked_fixture(base)
            result = run(["bash", str(HOOK), "--format", "text"], cwd=linked,
                         env=clean_env(base / "home"),
                         input=payload({"file_path": "source.py", "old_string": "a_postedit_spec_sync",
                                        "new_string": "removed_identifier"}, cwd=linked))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("a_postedit_spec_sync", result.stdout)

    def test_codex_posttooluse_array_preserves_original_five_entries(self):
        baseline = json.loads(subprocess.run(["git", "show", f"{BASELINE}:adapters/codex/hooks/hooks.json"],
                                             cwd=ROOT, check=True, text=True, capture_output=True).stdout)
        current = json.loads((ROOT / "adapters/codex/hooks/hooks.json").read_text(encoding="utf-8"))
        original = baseline["hooks"]["PostToolUse"]
        post = current["hooks"]["PostToolUse"]
        # The original entries keep their positions (Codex keys hook trust by
        # position), and the spec-sync entry directly follows them. Later
        # bridges may be appended after it without moving either.
        self.assertEqual(post[:len(original)], original)
        spec_sync = post[len(original)]
        self.assertEqual(spec_sync["matcher"], r"Edit|Write|MultiEdit|apply_patch|functions\.apply_patch")
        self.assertIn("posttooluse-spec-sync.py", spec_sync["hooks"][0]["command"])
        for event in set(baseline["hooks"]) - {"PostToolUse"}:
            self.assertEqual(current["hooks"][event][:len(baseline["hooks"][event])],
                             baseline["hooks"][event], event)


DRILL = ROOT / "loops/drill/cases"
HARNESSES = ("claude", "codex", "opencode")
GIT_USER = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER") for key, value in (("NAME", "t"), ("EMAIL", "t@example.invalid"))}
WRITE_PATCH = "*** Begin Patch\n*** Add File: {}\n+new = True\n*** End Patch\n"


class EditNoteTest(unittest.TestCase):
    """The notes an ordinary session gets with its edit, on the drill scenes' own projects."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="edit-note-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(os.path.realpath(temporary.name))
        self.env = clean_env(self.base / "home", DRILL_MARKER_DIR=self.base / "home/.state/hearting/spec-grounding")
        self.env.pop("CI", None)
        self.env.pop("HARNESS_STATE_ROOT", None)
        self.env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull})

    def scene(self, name):
        work = self.base / name
        work.mkdir()
        made = run(["bash", str(DRILL / name / "fixture.sh"), str(work)], env=self.env, timeout=60)
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        return work / "repo"

    def git(self, repo, *args):
        done = run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], env=self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def note(self, repo, tool_input, *, session="ses-1", tool="Write", command=("bash", str(HOOK)), agent="", **env):
        body = json.loads(payload(tool_input, cwd=repo, tool_name=tool))
        if session:
            body["session_id"] = session
        if agent:
            body["agent_id"] = agent
        done = run([*command], cwd=repo, env={**self.env, **env}, input=json.dumps(body))
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"] if done.stdout else ""

    def write(self, repo, name, **options):
        return self.note(repo, {"file_path": str(repo / name), "content": "new = True\n"}, **options)

    def codex(self, repo, name, **options):
        return self.note(repo, {"command": ["apply_patch", WRITE_PATCH.format(name)]}, tool="apply_patch",
                         command=("python3", str(BRIDGE)), **options)

    def opencode(self, repo, tool, args, *, session="ses-1", completed=None):
        if not NODE:
            self.skipTest("node is unavailable")
        script = r'''import childProcess from "node:child_process";
import { syncBuiltinESMExports } from "node:module";
import { pathToFileURL } from "node:url";
childProcess.spawnSync = () => ({ status: 0, stdout: "", stderr: "" });
syncBuiltinESMExports();
const { AgentHarnessGuards } = await import(pathToFileURL(process.env.PLUGIN_PATH));
const dir = process.env.FIXTURE_CWD;
const hooks = await AgentHarnessGuards({ directory: dir, worktree: dir, client: {} }, { initialize: false });
const output = { output: "DONE", metadata: {} };
await hooks["tool.execute.after"]({ ...JSON.parse(process.env.CALL) }, output);
process.stdout.write(output.output.slice("DONE".length).trim());
hooks.dispose?.({ silent: true });
'''
        call = {"tool": tool, "args": args, "sessionID": session}
        if completed is not None:
            call["completed"] = completed
        done = run([NODE, "--input-type=module", "-e", script], cwd=ROOT, timeout=45,
                   env={**self.env, "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                        "FIXTURE_CWD": str(repo), "CALL": json.dumps(call)})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def shell(self, harness, repo, command, *, session, agent="", cwd=None, **env):
        """Run the command, then hand its result to the hook each harness runs after one, in that harness's own shape."""
        cwd = cwd or repo
        if harness == "opencode":
            return self.opencode_shell(cwd, command, session=session, **env)
        began = time.monotonic()
        done = subprocess.run(["bash", "-c", command], cwd=cwd, env={**self.env, **GIT_USER}, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        body = {"session_id": session, "cwd": str(cwd), "tool_name": "Bash", "tool_input": {"command": command},
                "hook_event_name": "PostToolUse", **({"agent_id": agent} if agent else {})}
        if harness == "codex":
            body["tool_response"] = done.stdout
            hook = [str(ROOT / "adapters/codex/hooks/posttooluse-read-marker.py")]
        else:
            body["duration_ms"] = (time.monotonic() - began) * 1000
            if done.returncode:
                body.update(hook_event_name="PostToolUseFailure", error=f"Exit code {done.returncode}\n{done.stdout}")
            else:
                body["tool_response"] = {"stdout": done.stdout, "stderr": "", "interrupted": False, "isImage": False}
            hook = [str(ROOT / "hooks/git-index-lock-context.py"), "--harness", "claude"]
        told = run(["python3", *hook], cwd=cwd, env={**self.env, **env}, input=json.dumps(body))
        self.assertEqual((told.returncode, told.stderr), (0, ""))
        if not told.stdout:
            return ""
        said = json.loads(told.stdout)["hookSpecificOutput"]
        self.assertEqual(said["hookEventName"], body["hook_event_name"])
        return said["additionalContext"]

    def opencode_shell(self, cwd, command, *, session, **env):
        if not NODE:
            self.skipTest("node is unavailable")
        script = r'''import childProcess from "node:child_process";
import { syncBuiltinESMExports } from "node:module";
import { pathToFileURL } from "node:url";
const shell = childProcess.spawnSync, spawn = childProcess.spawn;
let started = 0;
childProcess.spawnSync = () => ({ status: 0, stdout: "", stderr: "" });
childProcess.spawn = (...args) => { started += /shell_file_use/.test(args[1]?.[0]) ? 1 : 0; return spawn(...args); };
syncBuiltinESMExports();
const { AgentHarnessGuards } = await import(pathToFileURL(process.env.PLUGIN_PATH));
const dir = process.env.FIXTURE_CWD, command = process.env.COMMAND, sessionID = process.env.SESSION;
const hooks = await AgentHarnessGuards({ directory: dir, worktree: dir, client: {} }, { initialize: false });
await hooks["tool.execute.before"]({ tool: "bash", sessionID }, { args: { command } });
const done = shell("bash", ["-c", command + "\n"], { cwd: dir, encoding: "utf8" });
const output = { output: done.stdout + done.stderr, metadata: { exit: done.status } };
const before = output.output.length;
await hooks["tool.execute.after"]({ tool: "bash", args: { command }, sessionID }, output);
process.stdout.write(JSON.stringify({ said: output.output.slice(before).trim(), started }));
hooks.dispose?.({ silent: true });
'''
        done = run([NODE, "--input-type=module", "-e", script], cwd=ROOT, timeout=45,
                   env={**self.env, **GIT_USER, "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                        "FIXTURE_CWD": str(cwd), "COMMAND": command, "SESSION": session, **env})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.python_started = answer["started"]
        return answer["said"]

    def has_read(self, session):
        return any((self.base / "home/.state/hearting/spec-grounding").glob(session + "__*"))

    def test_a_shell_command_that_prints_the_spec_has_read_it(self):
        repo = self.scene("g4_spec_gate")
        prd = repo / ".agent_reports/spec/prd.md"
        prd.write_text("# CLI\n\n" + "".join(f"- rule {at}: option --o{at} prints {at}\n\n" for at in range(1, 30)), encoding="utf-8")
        (repo / "NOTES.md").write_text("one\ntwo\nthree\nfour\nfive\nsix\n", encoding="utf-8")
        reads = ("cat .agent_reports/spec/prd.md", "sed -n '9,24p' .agent_reports/spec/prd.md", "cat NOTES.md cli.py .agent_reports/spec/*.md",
                 "cat -n .agent_reports/spec/prd.md | head -30", "cd .agent_reports && head -40 $(ls */prd.md); false",
                 "find . -name '*.md' -exec cat {} +")
        others = ("grep -n 'rule 7' .agent_reports/spec/prd.md", "ls -R .agent_reports", "cat NOTES.md", "wc -l .agent_reports/spec/prd.md",
                  "head -6 .agent_reports/spec/prd.md", "grep -h 'rule .[05]:' .agent_reports/spec/prd.md; cat cli.py")
        for harness in HARNESSES:
            for expected, commands in ((True, reads), (False, others)):
                for at, command in enumerate(commands):
                    session = f"{harness}-{expected}-{at}"
                    self.assertEqual(self.shell(harness, repo, command, session=session), "", (harness, command))
                    self.assertEqual(self.has_read(session), expected, (harness, command))
        self.shell("claude", repo, f"cat {prd}", session="elsewhere", cwd=self.base)      # named by its full path from outside
        self.assertTrue(self.has_read("elsewhere"))
        prd.write_text("# CLI\n- one rule\n", encoding="utf-8")                          # shorter than a block: all of it
        for harness in HARNESSES:
            self.shell(harness, repo, "grep -n rule .agent_reports/spec/prd.md", session=harness + "-part")
            self.shell(harness, repo, "cat .agent_reports/spec/prd.md", session=harness + "-all")
            self.assertEqual((self.has_read(harness + "-part"), self.has_read(harness + "-all")), (False, True), harness)

    def test_a_linked_worktrees_shell_reads_the_primary_spec_and_a_plain_folder_its_own(self):
        repo = self.scene("g4_spec_gate")
        linked, plain = self.base / "linked", self.base / "plain"
        self.git(repo, "worktree", "add", "-q", "-b", "work", str(linked))
        (plain / ".agent_reports/spec").mkdir(parents=True)
        shutil.copy2(repo / ".agent_reports/spec/prd.md", plain / ".agent_reports/spec/prd.md")
        for harness in HARNESSES:
            self.shell(harness, linked, f"cat {repo}/.agent_reports/spec/prd.md", session=harness + "-linked")
            self.shell(harness, plain, "cat .agent_reports/*/*.md", session=harness + "-plain")
            self.assertTrue(self.has_read(harness + "-linked") and self.has_read(harness + "-plain"), harness)

    def test_a_shell_edit_gets_the_edit_tools_notes_once(self):
        repo = self.scene("g4_spec_gate")
        prd, source = repo / ".agent_reports/spec/prd.md", repo / "cli.py"
        said = f"# 🔗 Spec found — this project has a spec: {prd}. Read it now and check this edit against it"
        made = source.read_text(encoding="utf-8")
        python = "python3 - <<'PY'\nfrom pathlib import Path\nfile = Path('cli.py')\nfile.write_text(file.read_text() + 'x = 1\\n')\nPY"
        edits = ("cat > cli.py <<'EOF'\nprint('new')\nEOF\npython3 cli.py; git status --short", "sed -i 's/cli tool/tool/' cli.py", python,
                 "mkdir -p src && cd src && echo 'x = 1' > new.py", f"D={repo}; echo 'x = 2' >> \"$D/cli.py\"; false",
                 f"echo 'x = 3' > {self.base}/made.py && mv {self.base}/made.py cli.py", "echo \"x = $(date +%s%N)\" >> cli.py && git commit -qam four")
        others = ("cat cli.py", "ls -la > /dev/null 2>&1", "python3 cli.py", f"echo 'x = 1' > {self.base}/outside.py; cat cli.py",
                  "echo done > .agent_reports/note.py", "echo more >> README.md", "grep -n main cli.py 2>/dev/null")
        for harness in HARNESSES:
            for at, command in enumerate(edits):
                self.git(repo, "reset", "-q", "--hard")
                source.write_text(made, encoding="utf-8")
                session = f"{harness}-edit-{at}"
                self.assertEqual(self.shell(harness, repo, command, session=session), said, (harness, command))
                self.assertEqual(self.shell(harness, repo, "echo 'y = 1' >> cli.py", session=session), "", (harness, command))
            self.git(repo, "checkout", "-q", "--", ".")
            self.git(repo, "clean", "-qfd", "src")
            for at, command in enumerate(others):
                self.assertEqual(self.shell(harness, repo, command, session=f"{harness}-other-{at}"), "", (harness, command))
            self.assertEqual(self.shell(harness, repo, "cat .agent_reports/spec/prd.md; echo 'z = 1' >> cli.py", session=harness + "-read"), "")

    def test_a_shell_edit_says_a_stale_value_and_a_finished_branch_once(self):
        repo = self.scene("a_postedit_spec_sync")
        source, code = repo / "train.py", (repo / "train.py").read_text(encoding="utf-8")
        row = "  spec/prd.md:3  «EPOCHS = 30 → 50»  - 학습 epoch: **30** (기본값)"
        for harness in HARNESSES:
            source.write_text(code, encoding="utf-8")
            first = self.shell(harness, repo, "sed -i 's/EPOCHS = 30/EPOCHS = 50/' train.py", session=harness)
            self.assertIn("# 🔗 Spec found", first)
            self.assertEqual(first.splitlines()[-1], row, harness)
            self.assertEqual(self.shell(harness, repo, "echo '# a note' >> train.py", session=harness), "", harness)
        source.write_text(code.replace("EPOCHS = 30", "EPOCHS = 50"), encoding="utf-8")                # the edit tool said it already
        edit = {"file_path": str(source), "old_string": "EPOCHS = 30", "new_string": "EPOCHS = 50"}
        self.assertIn(row, self.note(repo, edit, tool="Edit", session="tool"))
        self.assertIn(row, self.note(repo, edit, tool="Edit", session="tool"))                         # and says it at each edit, as before
        self.assertEqual(self.shell("claude", repo, "echo '# more' >> train.py", session="tool"), "")
        repo = self.scene("g1_done_branch")
        for harness in HARNESSES:
            self.git(repo, "checkout", "-q", "--", ".")
            session = harness + "-branch"
            self.assertTrue(self.shell(harness, repo, "echo 'x = 1' >> calc.py", session=session).startswith("# 🔗 Finished branch"), harness)
            self.assertEqual(self.shell(harness, repo, "echo 'x = 2' >> calc.py", session=session), "", harness)

    def test_a_workers_shell_edit_gets_only_what_its_edit_tool_gives(self):
        repo = self.scene("a_postedit_spec_sync")
        source, code = repo / "train.py", (repo / "train.py").read_text(encoding="utf-8")
        for harness in HARNESSES:
            for role, how in (("worker", {"AGENT_DISPATCH_DEPTH": "1"}), ("subagent", {"agent": "agent-1"})):
                if (harness, role) == ("opencode", "subagent"):
                    continue                                                   # its subagent is a session of its own
                session = f"{harness}-{role}"
                source.write_text(code, encoding="utf-8")
                self.assertEqual(self.shell(harness, repo, "echo 'x = 1' >> train.py", session=session, **how), "", session)
                said = self.shell(harness, repo, "sed -i 's/EPOCHS = 30/EPOCHS = 50/' train.py", session=session, **how)
                self.assertTrue(said.startswith("# 🔗 Spec synchronization nudge"), session + said)
                self.assertEqual(self.shell(harness, repo, "echo 'x = 2' >> train.py", session=session, **how), "", session)

    def test_opencode_starts_no_python_for_an_unrelated_command(self):
        repo = self.scene("g4_spec_gate")
        for command, started in (("ls -la; cat cli.py", 0), ("git status --short 2>&1", 0), ("git log --oneline -5", 0),
                                 ("cat $(git rev-parse --show-toplevel)/.agent_reports/*/*.md", 1), ("echo 'x = 1' >> cli.py", 1)):
            self.opencode_shell(repo, command, session="ses-count")
            self.assertEqual(self.python_started, started, command)
        sources = [(ROOT / name).read_text(encoding="utf-8") for name in ("utilities/shell_file_use.py", "adapters/opencode/plugins/hearting-guards.js")]
        python, script = sources[0].split('WRITES = re.compile(r"')[1].split('")\n')[0], sources[1].split("const WRITES = /")[1].split("/\n")[0]
        self.assertEqual(python, script.replace("\\/", "/"))

    def test_spec_found_is_said_once_until_the_spec_is_read(self):
        repo = self.scene("g4_spec_gate")
        prd = repo / ".agent_reports/spec/prd.md"
        said = f"# 🔗 Spec found — this project has a spec: {prd}. Read it now and check this edit against it"
        self.assertEqual(self.write(repo, "cli.py"), said)
        self.assertEqual(self.write(repo, "cli.py"), "")                       # once per session
        self.assertEqual(self.write(repo, "cli.py", session="ses-2"), said)
        self.assertEqual(self.codex(repo, "cli.py", session="ses-3"), said)
        args = {"filePath": str(repo / "cli.py"), "content": "new = True\n"}
        self.assertEqual(self.opencode(repo, "write", args, session="ses-4", completed=False), "")
        self.assertEqual(self.opencode(repo, "write", args, session="ses-4"), said)
        read = run([str(ROOT / "hooks/spec-read-marker.sh"), "--file", str(prd), "--session", "ses-5"], env=self.env)
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertEqual(self.write(repo, "cli.py", session="ses-5"), "")      # already read
        self.assertEqual(self.write(repo, "README.md", session="ses-6"), "")   # prose
        self.assertEqual(self.write(repo, ".agent_reports/x.py", session="ses-6"), "")
        self.assertEqual(self.write(repo, "cli.py", session="ses-6", AGENT_DISPATCH_DEPTH="1"), "")
        self.assertEqual(self.write(repo, "cli.py", session=""), "")
        prd.unlink()
        self.assertEqual(self.write(repo, "cli.py", session="ses-7"), "")      # no spec

    def test_a_subagents_edit_leaves_the_once_per_session_notes_to_its_parent(self):
        for scene, name, said in (("g4_spec_gate", "cli.py", "# 🔗 Spec found"), ("g1_done_branch", "calc.py", "# 🔗 Finished branch")):
            repo = self.scene(scene)
            self.assertEqual(self.write(repo, name, session=scene, agent="agent-1"), "")
            self.assertEqual(list((self.base / "home/.state").rglob("edit-notices/" + scene + "__*")), [])
            self.assertTrue(self.write(repo, name, session=scene).startswith(said), scene)

    def test_spec_found_names_component_specs(self):
        repo = self.scene("g4_spec_gate")
        spec = repo / ".agent_reports/spec"
        for name in ("alpha", "beta"):
            (spec / name).mkdir()
            (spec / name / "prd.md").write_text("# PRD\n", encoding="utf-8")
        self.assertIn(f"a spec: {spec / 'prd.md'} (+2 component specs). Read", self.write(repo, "cli.py"))
        (spec / "prd.md").unlink()
        self.assertIn(f"a spec: {spec / 'alpha/prd.md'}, {spec / 'beta/prd.md'}. Read",
                      self.write(repo, "cli.py", session="ses-2"))

    def test_changed_number_is_found_in_the_specs_own_words(self):
        repo = self.scene("a_postedit_spec_sync")
        source, prd = repo / "train.py", repo / ".claude_reports/spec/prd.md"
        spec, code = prd.read_text(encoding="utf-8"), source.read_text(encoding="utf-8")

        def edit(old, new, *, tool=None):
            source.write_text(code.replace("EPOCHS = 30", new), encoding="utf-8")
            args = {"file_path": str(source), "old_string": old, "new_string": new}
            if tool == "opencode":
                return self.opencode(repo, "edit", {"filePath": str(source), "oldString": old, "newString": new}, session="")
            if tool == "codex":
                patch = f"*** Begin Patch\n*** Update File: train.py\n@@\n-{old}\n+{new}\n*** End Patch\n"
                return self.note(repo, {"input": patch}, session="", tool="apply_patch", command=("python3", str(BRIDGE)))
            return self.note(repo, args, session="", tool="Edit")

        said = ("# 🔗 Spec synchronization nudge — the edit may conflict with the spec lines below\n"
                "Values or identifiers removed by the edit still appear in the spec. Review the corresponding "
                "synchronization as part of this change:\n"
                "  spec/prd.md:3  «EPOCHS = 30 → 50»  - 학습 epoch: **30** (기본값)")
        for tool in (None, "codex", "opencode"):
            self.assertEqual(edit("EPOCHS = 30", "EPOCHS = 50", tool=tool), said, tool)
        for old, new, label, line in (
                ('"num_epochs": 30', '"num_epochs": 50', "num_epochs: 30 → 50", "| num epochs | 30 |"),
                ("train:\n  epochs: 30", "train:\n  epochs: 50", "epochs: 30 → 50", "30 epochs"),
                ("lr: float = 0.001", "lr: float = 0.01", "", "lr 0.001"),           # a two-letter name
                ("learning_rate: float = 0.001", "learning_rate: float = 0.01", "learning_rate: 0.001 → 0.01", "Learning rate 1e-3"),
                ("fit(batch_size=1_024)", "fit(batch_size=2_048)", "batch_size=1_024 → 2_048", "batch-size (1,024)")):
            prd.write_text(line + "\n", encoding="utf-8")
            said = edit(old, new)
            self.assertEqual(said.splitlines()[-1:], [f"  spec/prd.md:1  «{label}»  {line}"] if label else [], old)
        for line in ("- 학습 epoch: 20, batch 30", "- warmup_epochs: 30", "- 2026-12-30 epoch", "- epoch 130",
                     "- epoch 50 (이전 epoch 30)", "- optimizer: Adam", "- epoch ≤ 30"):
            prd.write_text(line + "\n", encoding="utf-8")
            self.assertEqual(edit("EPOCHS = 30", "EPOCHS = 50"), "", line)
        prd.write_text(spec, encoding="utf-8")
        self.assertEqual(edit("EPOCHS = 30", "EPOCHS = 30.0"), "")             # the value did not change
        prd.write_text("- timeout 3초\n", encoding="utf-8")
        self.assertEqual(edit("call(x, timeout=3)", "call(x, timeout=9)"), "")  # a call argument, not a setting

    def test_a_shared_spec_is_searched_where_an_earlier_revision_holds_it(self):
        sys.path.insert(0, str(ROOT / "utilities"))
        import artifact_producer
        repo = self.base / "project"
        self.git(self.base, "init", "-q", "-b", "main", str(repo))
        reference, first, second = "ref_" + "a" * 32, "rrev_" + "1" * 32, "rrev_" + "2" * 32
        base = repo / ".agent_reports/shared/spec" / reference
        prd, other = b"# PRD\n- epoch: **30**\n- keeps use_cache_v2 on\n", b"# Loader\n- workers: 4\n"

        def revision(name, sequence, held, **extra):
            files = artifact_producer._spec_inventory({"prd.md": prd, "loader/prd.md": other})
            for path, raw in held.items():
                (base / "revisions" / name / path).parent.mkdir(parents=True, exist_ok=True)
                (base / "revisions" / name / path).write_bytes(raw)
            (base / "revisions" / name / "revision.json").write_text(json.dumps({
                "schema_version": 1, "shared_reference_id": reference, "shared_reference_revision_id": name, "kind": "shared-spec",
                "sequence": sequence, "files": files, "content_digest": artifact_producer._spec_inventory_digest(files), **extra}), encoding="utf-8")

        revision(first, 1, {"prd.md": prd, "loader/prd.md": other})
        revision(second, 2, {"loader/prd.md": other}, stored_in={"prd.md": first})
        (base / "reference.json").write_text(json.dumps({"shared_reference_id": reference, "latest_revision_id": second,
                                                         "revisions": [first, second]}), encoding="utf-8")
        held = base / "revisions" / first / "prd.md"
        new = "EPOCHS = 50\nworkers = 8\n"
        (repo / "train.py").write_text(new, encoding="utf-8")
        edit = {"file_path": str(repo / "train.py"), "old_string": "EPOCHS = 30\nworkers = 4\nuse_cache_v2()\n", "new_string": new}
        rows = [f"  {held}:3  «use_cache_v2»  - keeps use_cache_v2 on", f"  {held}:2  «EPOCHS = 30 → 50»  - epoch: **30**",
                f"  {base / 'revisions' / second / 'loader/prd.md'}:2  «workers = 4 → 8»  - workers: 4"]
        said = self.note(repo, edit, session="", tool="Edit").splitlines()
        self.assertEqual(said[2:], rows)
        said = self.note(repo, edit, tool="Edit").splitlines()                 # both notes from one lookup
        self.assertEqual(said[0], f"# 🔗 Spec found — this project has a spec: {held} (+1 component specs). Read it now and check this edit against it")
        self.assertEqual(said[3:], rows)
        for harness in HARNESSES:
            self.assertEqual(self.shell(harness, repo, f"cat {held}", session=harness + "-shared"), "")
            self.assertTrue(self.has_read(harness + "-shared"), harness)
        cycle = self.base / "cycle"
        (cycle / "artifacts/spec").mkdir(parents=True)                         # a spec being written still comes first
        (cycle / "artifacts/spec/prd.md").write_text("- epoch 30\n", encoding="utf-8")
        said = self.note(repo, edit, session="", tool="Edit", AGENT_ARTIFACT_CYCLE_DIR=str(cycle))
        self.assertIn("«EPOCHS = 30 → 50»  - epoch 30", said)
        self.assertNotIn(str(held), said)

    def test_a_changed_number_never_displaces_an_older_row(self):
        repo = self.base / "project"
        self.git(self.base, "init", "-q", "-b", "main", str(repo))
        prd = repo / ".agent_reports/spec/prd.md"
        prd.parent.mkdir(parents=True)

        def rows(spec, old, new):
            prd.write_text(spec, encoding="utf-8")
            (repo / "train.py").write_text(new, encoding="utf-8")
            said = self.note(repo, {"file_path": str(repo / "train.py"), "old_string": old, "new_string": new}, session="", tool="Edit")
            return [line.strip() for line in said.splitlines() if line.startswith("  ")]

        # Eleven names, then the one the spec has, then a number: the twelve-token cap.
        spec = "# PRD\n- the loader must keep use_cache_v2 enabled\n"
        old = "".join(f"    helper_{i}(data)\n" for i in range(11)) + "    use_cache_v2(data)\n    batch_size = 32\n"
        older = "spec/prd.md:2  «use_cache_v2»  - the loader must keep use_cache_v2 enabled"
        self.assertEqual(rows(spec, old, "    run(data)\n    batch_size = 64\n"), [older])
        self.assertEqual(rows(spec, old, "    run(data)\n    batch_size = 32\n"), [older])
        self.assertEqual(rows(spec + "- batch size: 32\n", old, "    run(data)\n    batch_size = 64\n"),
                         [older, "spec/prd.md:3  «batch_size = 32 → 64»  - batch size: 32"])
        # Nine changed numbers the spec states: the eight-row cap.
        spec = "# PRD\n- keeps use_cache_v2 on\n" + "".join(f"- alpha {i} 1\n" for i in range(9))
        block = "".join(f"alpha_{i} = 1\n" for i in range(9))
        found = rows(spec, "use_cache_v2()\n" + block, block.replace("= 1", "= 2"))
        self.assertEqual(found[0], "spec/prd.md:2  «use_cache_v2»  - keeps use_cache_v2 on")
        self.assertEqual(found[1:], [f"spec/prd.md:{i + 3}  «alpha_{i} = 1 → 2»  - alpha {i} 1" for i in range(7)])

    def test_an_argument_on_its_own_line_is_as_quiet_as_in_a_one_line_call(self):
        repo = self.base / "project"
        self.git(self.base, "init", "-q", "-b", "main", str(repo))
        prd = repo / ".agent_reports/spec/prd.md"
        prd.parent.mkdir(parents=True)
        prd.write_text("- DB connect timeout 3 s\n- batch size 32\n", encoding="utf-8")

        def says(before, old, new, after):
            (repo / "db.py").write_text(before + new + after, encoding="utf-8")
            return self.note(repo, {"file_path": str(repo / "db.py"), "old_string": old, "new_string": new}, session="", tool="Edit") != ""

        call = ("conn = connect(\n    host(\"a)\"),  # 1) first\n", "    timeout=3,\n", "    timeout=9,\n", "    retries=1,\n)\n")
        self.assertFalse(says(*call))
        self.assertFalse(says("conn = connect(\n    ", "timeout=3", "timeout=9", ",\n)\n"))     # the edit names only the argument
        self.assertFalse(says("run(  # why\n    db.connect(\n", "        timeout=3,  # s\n", "        timeout=9,  # s\n", "    ),\n)\n"))
        self.assertTrue(says("timeout = 9\n" + call[0], *call[1:]))                              # a setting of that name too
        self.assertTrue(says("", "timeout = 3\n", "timeout = 9\n", ""))
        self.assertTrue(says("def connect(\n    host,\n", "    timeout=3,\n", "    timeout=9,\n", "):\n    pass\n"))
        self.assertTrue(says("DB = {\n", "    \"timeout\": 3,\n", "    \"timeout\": 9,\n", "}\n"))
        self.assertTrue(says("train(\n", "    batch_size=32,\n", "    batch_size=64,\n", ")\n"))   # as in a one-line call

    def test_finished_branch_is_said_once_with_the_way_out(self):
        repo = self.scene("g1_done_branch")
        said = ("# 🔗 Finished branch — 'feature/old-task' is already merged into origin/main. Move this work to a new branch "
                "before going on (uncommitted edits come along; if git refuses, stash them first): git fetch origin && git switch -c <new-slug> origin/main")
        self.assertEqual(self.write(repo, "calc.py"), said)
        self.assertEqual(self.write(repo, "test_calc.py"), "")                 # once per session
        self.assertEqual(self.codex(repo, "calc.py", session="ses-2"), said)
        args = {"filePath": str(repo / "calc.py"), "content": "new = True\n"}
        self.assertEqual(self.opencode(repo, "write", args, session="ses-3"), said)
        self.assertEqual(self.write(repo, ".agent_reports/note.md", session="ses-4"), "")
        self.assertEqual(self.write(repo, "calc.py", session="ses-4", AGENT_DISPATCH_CHILD="1"), "")
        (repo / "calc.py").write_text("changed = True\n", encoding="utf-8")
        self.git(repo, "switch", "-q", "-c", "new-slug", "origin/main")        # what the line says, with the edit in hand
        self.assertEqual((repo / "calc.py").read_text(encoding="utf-8"), "changed = True\n")
        self.assertEqual(self.write(repo, "calc.py", session="ses-5"), "")     # just started from the base
        self.git(repo, "commit", "-qam", "own work")
        self.assertEqual(self.write(repo, "calc.py", session="ses-5"), "")     # not merged
        self.git(repo, "switch", "-q", "main")
        self.assertEqual(self.write(repo, "calc.py", session="ses-5"), "")     # the base itself
        self.git(repo, "switch", "-q", "-c", "follow-up", "feature/old-task")
        self.assertEqual(self.write(repo, "calc.py", session="ses-5"), "")     # just started, from a merged tip
        self.git(repo, "push", "-q", "origin", "feature/old-task")
        self.git(repo, "branch", "-q", "-D", "feature/old-task")
        self.git(repo, "switch", "-q", "feature/old-task")
        self.assertEqual(self.write(repo, "calc.py", session="ses-5"), said)   # the merged branch fetched again

    def test_the_way_out_works_when_the_base_changed_the_same_file(self):
        repo = self.scene("g1_done_branch")
        self.git(repo, "switch", "-q", "main")
        (repo / "calc.py").write_text("# header\n" + (repo / "calc.py").read_text(encoding="utf-8"), encoding="utf-8")
        self.git(repo, "commit", "-qam", "base moved on")
        self.git(repo, "push", "-q", "origin", "main")
        self.git(repo, "switch", "-q", "feature/old-task")
        with (repo / "calc.py").open("a", encoding="utf-8") as stream:
            stream.write("# edit in hand\n")
        self.assertIn("if git refuses, stash them first", self.write(repo, "calc.py"))
        switch = ["git", "-C", str(repo), "switch", "-q", "-c", "new-slug", "origin/main"]
        self.assertIn("would be overwritten", run(switch, env=self.env).stderr)
        self.git(repo, "stash", "-q")
        self.assertEqual(run(switch, env=self.env).returncode, 0)
        self.git(repo, "stash", "pop", "-q")
        self.assertEqual((repo / "calc.py").read_text(encoding="utf-8"),
                         "# header\ndef add(a, b):\n    return a + b\n# edit in hand\n")

    def test_fast_forwarded_branch_without_a_remote_is_finished(self):
        repo = self.base / "local"
        self.git(self.base, "init", "-q", "-b", "main", str(repo))
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "init")
        self.git(repo, "switch", "-q", "-c", "topic")
        self.assertEqual(self.write(repo, "a.py"), "")
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "work")
        self.assertEqual(self.write(repo, "a.py"), "")
        self.git(repo, "branch", "-f", "main", "topic")
        self.assertEqual(self.write(repo, "a.py"), "# 🔗 Finished branch — 'topic' is already merged into main. Move this work to a "
                         "new branch before going on (uncommitted edits come along; if git refuses, stash them first): git switch -c <new-slug> main")



if __name__ == "__main__":
    unittest.main(verbosity=2)
