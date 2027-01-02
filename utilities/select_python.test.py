#!/usr/bin/env python3
"""An old python3 first on PATH: every entrance finds a newer one or says so in one line.

`old/python3` stands for macOS's 3.9.6. It answers the version questions and records any other
use, so a program that still runs on it fails the test even when its own errors are swallowed.
The root under test is this checkout with one change: the selector's machine-wide folders
(/usr/local/bin, /opt/..., /usr/bin) point at a folder the test owns, so the Pythons of the
machine that runs the test cannot answer for the missing one.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SELECTOR = "utilities/select-python.sh"
TOOLS = ("sh", "bash", "env", "cat", "dirname", "basename", "readlink", "git", "sed", "awk", "grep",
         "date", "mkdir", "rm", "find", "mktemp", "tr", "head", "tail", "cut", "sort", "uname", "node",
         "touch", "mv", "ls", "ps", "stat", "wc", "id", "sleep", "chmod", "ln", "cp", "timeout")
OLD = """#!/bin/sh
case "$1" in
  -V|--version) echo "Python 3.9.6"; exit 0 ;;
  -c) case "$2" in *"sys.version_info < (3, 11)"*) exit 1 ;; esac ;;
esac
printf '%s\\n' "$*" >> "{log}"
printf 'Traceback (most recent call last):\\nTypeError: old python\\n' >&2
exit 1
"""


class OldPythonFirst(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="select-python-")
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.log = self.tmp / "old-python.log"
        self.home = self.tmp / "home"
        self.old = self.executable(self.tmp / "old/python3", OLD.replace("{log}", str(self.log)))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name in TOOLS:
            found = shutil.which(name)
            if found:
                (self.bin / name).symlink_to(found)
        self.root = self.tmp / "root"
        self.link_tree(ROOT, self.root, {SELECTOR, "hooks/run-hook.sh", "tools/install/harness.sh",
                                         "tools/memory/mem.py"})
        selector = self.root / SELECTOR
        text = re.sub(r"(?<=:)/(?=(?:opt|usr|Library)/)", f"{self.tmp}/machine/", selector.read_text())
        self.assertIsNone(re.search(r":/(?:opt|usr|Library)/", text))
        selector.write_text(text)
        # The installed shape: the adapter's own wrappers stand in front of the hooks they call.
        (self.home / ".claude/hooks").mkdir(parents=True)
        (self.home / ".claude/utilities").symlink_to(self.root / "utilities")
        for entry in (ROOT / "adapters/claude/hooks").iterdir():
            shared = entry.is_symlink() and entry.resolve() == ROOT / "hooks" / entry.name
            (self.home / ".claude/hooks" / entry.name).symlink_to(self.root / "hooks" / entry.name if shared else entry)
        (self.home / ".local/share/hearting").mkdir(parents=True)
        (self.home / ".local/share/hearting/current").symlink_to(self.root)
        (self.home / ".codex").mkdir()
        (self.home / ".codex/hearting").symlink_to(self.root)

    @staticmethod
    def executable(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)
        return path

    def link_tree(self, source, target, copied):
        """`source` as links, with the `copied` files as real files (and real folders above them)."""
        target.mkdir()
        inner = {name.split("/", 1)[0] for name in copied if "/" in name}
        for entry in source.iterdir():
            if entry.name in inner:
                self.link_tree(entry, target / entry.name,
                               {name.split("/", 1)[1] for name in copied if name.startswith(entry.name + "/")})
            elif entry.name in copied:
                shutil.copy2(entry, target / entry.name)
            elif entry.name not in {".git", ".agent_reports", ".agent_runtime"}:
                (target / entry.name).symlink_to(entry)

    def new_python(self, relative):
        path = self.tmp / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(sys.executable)
        return path

    def env(self, *path, **extra):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("AGENT_", "HEARTING_PYTHON", "CLAUDE_", "CODEX_"))}
        env.update(HOME=str(self.home), CLAUDE_CONFIG_DIR=str(self.home / ".claude"),
                   XDG_DATA_HOME=str(self.home / ".local/share"),
                   PATH=":".join(map(str, (*path, self.bin))), PYTHONDONTWRITEBYTECODE="1", **extra)
        return env

    def run_in(self, command, env, payload=""):
        return subprocess.run(command, input=payload, capture_output=True, text=True, env=env,
                              cwd=self.home, timeout=60)

    def used_old(self):
        return self.log.read_text() if self.log.exists() else ""

    def select(self, *path, shell="sh"):
        script = 'set -eu; . "$1"; printf "%s\\n%s" "$HEARTING_PYTHON" "$HEARTING_PYTHON_ERROR"'
        result = self.run_in([shell, "-c", script, shell, str(self.root / SELECTOR)], self.env(*path))
        self.assertEqual(result.stderr, "")
        return result.stdout.split("\n")

    def registered(self, config):
        """(command, hook) of every registered hook that goes through a runner."""
        for entries in json.loads((ROOT / config).read_text())["hooks"].values():
            for entry in entries:
                for hook in entry["hooks"]:
                    if "run-hook.sh" in hook["command"]:
                        yield hook["command"]

    # --- the choice ---

    def test_a_new_enough_python3_on_path_stays_and_is_not_started(self):
        stub = self.executable(self.tmp / "new/python3.12", OLD.replace("{log}", str(self.log)))
        (self.tmp / "new/python3").symlink_to(stub)
        for shell in ("sh", "bash"):
            with self.subTest(shell=shell):
                self.assertEqual(self.select(self.tmp / "new", shell=shell), ["python3", ""])
        self.assertEqual(self.used_old(), "")

    def test_one_shim_behind_every_version_name_is_asked_for_its_version(self):
        (self.old.parent / "python3.9").symlink_to(self.old)
        (self.old.parent / "python3.12").symlink_to(self.old)
        chosen = self.new_python("home/.local/bin/python3")
        self.assertEqual(self.select(self.old.parent)[0], str(chosen))

    def test_a_newer_python_is_found_later_on_path_then_in_the_usual_folders(self):
        versioned = self.new_python("home/.local/bin/python3.12")
        for shell in ("sh", "bash"):
            self.assertEqual(self.select(self.old.parent, shell=shell), [str(versioned), ""])
        # the plain name wins over a versioned one: PyYAML was installed for it
        plain = self.new_python("home/anaconda3/bin/python3")
        self.assertEqual(self.select(self.old.parent)[0], str(plain))
        later = self.new_python("later/python3")
        self.assertEqual(self.select(self.old.parent, later.parent)[0], str(later))

    def test_no_newer_python_names_what_path_has(self):
        _, error = self.select(self.old.parent)
        self.assertIn(f"Python 3.11 or newer is required, but {self.old} is Python 3.9.6.", error)
        self.assertIn("no python3 is on PATH", self.select()[1])

    # --- the command ---

    def test_command_runs_on_the_newer_python_and_leaves_path_alone(self):
        chosen = self.new_python("home/.local/bin/python3")
        env = self.env(self.old.parent)
        probe = "import os, sys; print(sys.executable); print(os.environ['PATH'])"
        (self.root / "utilities/_probe.py").write_text(probe)
        self.executable(self.root / "utilities/_probe_sh.sh",
                        f'#!/bin/sh\n"${{HEARTING_PYTHON:-python3}}" -c "{probe}"\n')
        harness = str(self.root / "tools/install/harness.sh")
        for name in ("_probe", "_probe_sh"):
            result = self.run_in(["sh", harness, "run", name], env)
            self.assertEqual((result.returncode, result.stdout.split("\n")[:2]),
                             (0, [str(chosen), env["PATH"]]), result.stderr)
        for arguments in (("status",), ("run", "usage-check"), ("run", "model-config", "--help"),
                          ("run", "dispatch-state-root")):
            result = self.run_in(["sh", harness, *arguments], env)
            self.assertNotIn("Traceback", result.stdout + result.stderr, arguments)
        self.assertEqual(self.used_old(), "")

    def test_command_without_a_newer_python_says_so_in_one_line(self):
        for arguments in (("status",), ("run", "usage-check"), ("open",)):
            result = self.run_in(["sh", str(self.root / "tools/install/harness.sh"), *arguments],
                                 self.env(self.old.parent))
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
            self.assertIn("harness: Python 3.11 or newer is required, but ", result.stderr)
            self.assertIn("Python 3.9.6", result.stderr)
        self.assertEqual(self.used_old(), "")

    # --- the memory command, a Python file that PATH's first python3 starts ---

    def mem(self, *path):
        """`mem` by its PATH link, where python3 runs the file as Python 3.9.6."""
        as_old = ("import runpy, sys; sys.version_info = (3, 9, 6); sys.argv = sys.argv[1:]; "
                  "runpy.run_path(sys.argv[0], run_name='__main__')")
        self.executable(self.old, OLD.split("printf", 1)[0]
                        + f"exec {shlex.quote(sys.executable)} -c {shlex.quote(as_old)} \"$@\"\n")
        (self.bin / "mem").symlink_to(self.root / "tools/memory/mem.py")
        return self.run_in(["mem", "recall", "two words", "--json"],
                           self.env(*path, MEM_STORE=str(self.tmp / "store")))

    def test_mem_starts_again_on_the_newer_python_with_its_arguments(self):
        ran = self.tmp / "ran"
        self.executable(self.home / ".local/bin/python3", f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{ran}'\n"
                                                          f"exec {shlex.quote(sys.executable)} \"$@\"\n")
        result = self.mem(self.old.parent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ran.read_text().split("\n")[:5],
                         [str(self.root / "tools/memory/mem.py"), "recall", "two words", "--json", ""])

    def test_mem_without_a_newer_python_says_so_in_one_line(self):
        result = self.mem(self.old.parent)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        self.assertIn(f"mem: Python 3.11 or newer is required, but {self.old} is Python 3.9.6.", result.stderr)

    # --- the hooks ---

    def test_hooks_run_on_the_newer_python(self):
        self.new_python("home/.local/bin/python3")
        env = self.env(self.old.parent)
        payload = {"cwd": str(self.home), "tool_name": "Read",
                   "tool_input": {"file_path": str(self.home / "spec/prd.md")}, "tool_response": {}}
        (self.home / "spec").mkdir()
        (self.home / "spec/prd.md").write_text("fixture\n")
        wanted = ("core-write-guard.py", "route-presence-gate.py", "start-receipt-context.py",
                  "worker-state-compact.py", "spec-read-marker.sh", "spec-sync-nudge.sh", "session-card-inject.sh",
                  "capability-grounding-marker.sh", "stage-dispatch-reminder.sh", "subagent-model-default.sh",
                  "posttooluse-read-marker.py", "posttooluse-design-check.py", "userprompt-lifecycle.py",
                  "sessionstart-lifecycle.py")
        hooks = {}
        for config, event in (("adapters/claude/settings.json", "PostToolUse"),
                              ("adapters/codex/hooks/hooks.json", "UserPromptSubmit")):
            for command in self.registered(config):
                for name in wanted:
                    if re.search(rf"[ /]{re.escape(name)}\b", command):
                        hooks.setdefault(name, (command, event))
        self.assertEqual(set(hooks), set(wanted))

        def run(name):
            command, event = hooks[name]
            return name, self.run_in(["sh", "-c", command], env, json.dumps(
                {**payload, "session_id": f"select-{name}", "hook_event_name": event, "prompt": "hello"}))
        with ThreadPoolExecutor(6) as pool:
            for name, result in pool.map(run, hooks):
                with self.subTest(hook=name):
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.used_old(), "", "ran on the old python3")

    def test_no_registered_hook_blocks_without_a_newer_python(self):
        env = self.env(self.old.parent)

        def run(command):
            return command, self.run_in(["sh", "-c", command], env, "{}")
        commands = [*self.registered("adapters/claude/settings.json"),
                    *self.registered("adapters/codex/hooks/hooks.json")]
        self.assertGreater(len(commands), 50)
        with ThreadPoolExecutor(4) as pool:
            for command, result in pool.map(run, commands):
                with self.subTest(command=command):
                    self.assertNotEqual(result.returncode, 2)   # 2 is the one code that blocks
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
                    self.assertIn("skipped: Python 3.11 or newer is required", result.stderr)
        self.assertEqual(self.used_old(), "")

    # --- the OpenCode plugin ---

    def opencode(self, env):
        script = """
          const { AgentHarnessGuards } = await import(process.env.PLUGIN)
          const hooks = await AgentHarnessGuards({ directory: process.env.HOME, worktree: process.env.HOME, client: {} })
          for (const [tool, args] of [["write", { filePath: process.env.HOME + "/a.txt", content: "x" }],
                                      ["bash", { command: "true" }]]) {
            await hooks["tool.execute.before"]({ tool, sessionID: "ses_select", callID: tool }, { args })
          }
          console.log(JSON.stringify({ python: process.env.HEARTING_PYTHON || "", path: process.env.PATH }))
          process.exit(0)
        """
        plugin = ROOT / "adapters/opencode/plugins/hearting-guards.js"
        return self.run_in(["node", "--input-type=module", "-e", script],
                           {**env, "PLUGIN": plugin.as_uri(), "AGENT_HOME": str(self.root)})

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_opencode_helpers_run_on_the_newer_python(self):
        chosen = self.new_python("home/.local/bin/python3")
        env = self.env(self.old.parent)
        result = self.opencode(env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"python": str(chosen), "path": env["PATH"]})
        self.assertEqual((result.stderr, self.used_old()), ("", ""))

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_opencode_tools_are_not_blocked_without_a_newer_python(self):
        result = self.opencode(self.env(self.old.parent))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["python"], "")
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        self.assertIn("hearting: Python 3.11 or newer is required", result.stderr)


if __name__ == "__main__":
    unittest.main()
