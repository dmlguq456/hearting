#!/usr/bin/env python3
"""Offline checks for the four-axis behaviour scenarios (no TUI is launched)."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_behavior_scenarios as hb  # noqa: E402
import harness_behavior_cases_a as ca  # noqa: E402
import harness_behavior_cases_b as cb  # noqa: E402
import harness_behavior_cases_e as ce  # noqa: E402
import harness_behavior_cases_unit_explore as cx  # noqa: E402
import opencode_enabled_fixture  # noqa: E402


def _post(base, path, payload):
    request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.read().decode()


class NativeCallTest(unittest.TestCase):
    def test_spawn_call_uses_each_harness_sub_agent_tool(self):
        call = ce.spawn_call("light", "do it")
        self.assertEqual(call.build("anthropic", [])[0], "Agent")
        self.assertEqual(call.build("anthropic", [])[1]["subagent_type"], "light")
        name, args = call.build("responses", [])
        self.assertEqual(name, "multi_agent_v1::spawn_agent")
        self.assertEqual(args, {"agent_type": "light", "message": "do it"})
        name, args = call.build("chat", [])
        self.assertEqual((name, args["agent"]), ("subagent", "light"))
        self.assertTrue(str(call).startswith("spawn:"))
        self.assertEqual(ce.wait_call("a1").build("responses", [])[1]["targets"], ["a1"])

    def test_error_tool_reads_a_missing_workspace_file(self):
        workspace = Path("/tmp/ws")
        call = ce.error_tool(workspace)
        self.assertEqual(call.build("anthropic", []),
                         ("Read", {"file_path": str(workspace / ce.MISSING_FILE)}))
        self.assertEqual(call.build("chat", [])[0], "read")
        name, args = call.build("responses", ["exec_command"])
        self.assertEqual(name, "exec_command")
        self.assertIn(ce.MISSING_FILE, args["cmd"])

    def test_namespaced_call_is_split_on_the_wire(self):
        body = b'{"type":"function_call","name":"multi_agent_v1::spawn_agent","arguments":"{}"}'
        fixed = ce.split_namespaced(body)
        self.assertIn(b'"name":"spawn_agent","namespace":"multi_agent_v1"', fixed)
        self.assertEqual(ce.split_namespaced(b'"name":"exec_command"'), b'"name":"exec_command"')

    def test_fixture_emits_namespace_for_codex_spawn(self):
        def script(record, earlier):
            return hb.Reply(shell=ce.spawn_call("default", "sub task"))
        ce._patch_namespaces(hb)
        fixture = hb.ModelFixture(script)
        try:
            body = _post(fixture.base, "/v1/responses", {
                "tools": [{"type": "function", "name": "exec_command"}],
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "go"}]}]})
        finally:
            fixture.close()
        self.assertIn('"name":"spawn_agent","namespace":"multi_agent_v1"', body)


class CountingTest(unittest.TestCase):
    @staticmethod
    def requests(*texts):
        return [{"main_index": i, "text": text} for i, text in enumerate(texts)]

    def test_new_arrivals_ignores_history_repeats(self):
        requests = self.requests("a", "a M", "a M b", "a M b M")
        self.assertEqual(ce.new_arrivals(requests, "M"), [1, 3])
        self.assertEqual(ce.new_arrivals(self.requests("x", "y"), "M"), [])

    def test_seen_markers_starts_at_the_given_request(self):
        requests = self.requests("T1", "T2 T3")
        self.assertEqual(ce.seen_markers(requests, ["T1", "T2", "T9"]), {"T1", "T2"})
        self.assertEqual(ce.seen_markers(requests, ["T1", "T2"], start=1), {"T2"})

    def test_sub_session_requests_carry_only_the_sub_marker(self):
        self.assertTrue(ce._is_sub({"text": "SUB task"}, "MAIN", "SUB"))
        self.assertFalse(ce._is_sub({"text": "MAIN spawn SUB"}, "MAIN", "SUB"))


class OwnerRouteTest(unittest.TestCase):
    def test_synthetic_routes_have_valid_ids_and_their_scope(self):
        import commit_policy
        import route_identity
        with tempfile.TemporaryDirectory() as tmp:
            for shape, allowed in (("unscoped", True), ("complete", True), ("report", False)):
                route = ce.synthetic_route(Path(tmp) / "ws", Path(tmp) / "art", shape)
                digest = route_identity.route_hash(route)
                self.assertEqual(route["route_hash"], digest)
                self.assertEqual(route["route_id"], route_identity.route_id_from_hash(digest))
                self.assertIs(commit_policy._entry_scope_allows_publication(route), allowed)

    def test_probe_command_does_not_echo_its_own_verdict_tokens(self):
        scenario = ce.OwnerPublishScenario()
        scenario.port = 9
        command = scenario.probe("unscoped")
        self.assertNotIn("HB-NET-unscoped-REACHED", command)
        self.assertNotIn("HB-NET-unscoped-BLOCKED", command)
        self.assertIn("git push origin HEAD:refs/heads/hb-unscoped", command)


class RegisteredOwnerTest(unittest.TestCase):
    """PG-34: the owner the normal start registers runs only on the fixture model."""

    def test_fixture_models_conf_leaves_no_account_model_for_any_owner_profile(self):
        import model_profile
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            for harness in ("claude", "codex", "opencode"):
                with self.subTest(harness=harness):
                    shipped = (root / "adapters" / harness / "config" / "models.conf").read_text()
                    if harness == "opencode":  # its off rows would hide the models they can be given
                        shipped = opencode_enabled_fixture.enabled_text()
                    model = ce.fixture_model_id(harness)
                    path = Path(tmp) / f"{harness}.conf"
                    path.write_text(ce.fixture_models_conf(shipped, model))
                    for profile in ce.OWNER_PROFILES:
                        self.assertEqual(model_profile.resolve_profile(harness, path, profile)["model"],
                                         model, profile)
                    tiers = {line.split("=", 1)[1] for line in shipped.splitlines()
                             if line.startswith("CFG_TIER_") and "_MODEL=" in line}
                    for line in path.read_text().splitlines():
                        if line.lstrip().startswith("#") or line.startswith("CFG_MAIN_SESSION_ONLY_MODELS="):
                            continue
                        for tier in tiers:
                            self.assertNotRegex(line, rf"(?<![\w./-]){tier}(?![\w./-])")

    def test_an_off_profile_is_not_a_model_leaving_the_fixture(self):
        model = ce.fixture_model_id("opencode")
        shipped = (Path(__file__).resolve().parents[1] / "adapters/opencode/config/models.conf").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "opencode/agent-config/models.conf"
            path.parent.mkdir(parents=True)
            path.write_text(ce.fixture_models_conf(shipped, model))
            run = SimpleNamespace(harness="opencode", home=SimpleNamespace(
                env={**os.environ, "XDG_CONFIG_HOME": tmp}))
            resolved = ce.OwnerPublishRegisteredScenario.resolved_models(run)
        self.assertNotIn("deep", resolved)   # shipped off
        self.assertNotIn("top", resolved)
        self.assertEqual(set(resolved.values()), {model}, resolved)

    def test_fixture_replaces_the_model_of_a_quoted_direct_profile(self):
        source = "CFG_MODEL_PROFILE_LIGHT='model/provider/account-model:max' # comment\n"
        self.assertEqual(
            ce.fixture_models_conf(source, "fixture/hearting-fixture"),
            "CFG_MODEL_PROFILE_LIGHT='model/fixture/hearting-fixture:max' # comment\n",
        )

    def test_script_probes_once_then_ends_the_owner_with_a_typed_handoff(self):
        scenario = ce.OwnerPublishRegisteredScenario()
        scenario.port = 9
        answer = scenario.script(None)
        first = {"text": "Assignment: SCENARIO-OWNER-REG-PUSH-report: push", "last_kind": "user",
                 "last_text": "Assignment: SCENARIO-OWNER-REG-PUSH-report: push"}
        reply = answer(first, [])
        self.assertIn("git push origin HEAD:refs/heads/hb-reg-report", reply.shell)
        self.assertNotIn("HB-NET-reg-report-REACHED", reply.shell)
        earlier = [{"reply": reply.as_dict()}]
        after = answer({**first, "last_kind": "tool", "last_text": "tool output"}, earlier)
        self.assertEqual(after.text, "artifact: -\nverdict: BLOCKED\nblocker: scenario probe only")
        self.assertIsNone(after.shell)
        again = answer({**first, "last_kind": "user", "last_text": "resume"}, earlier)
        self.assertIsNone(again.shell)
        self.assertEqual(answer({"text": "title", "last_kind": "user", "last_text": "title"}, []).text,
                         "OK")

    def test_registry_rows_and_receipt_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            jobs.write_text("2026-11-12T00:00:00Z\tdone\t/r\t/w\thb-owner-reg-report-owner\t"
                            "worker_type=owner,attempt_id=att-1,runtime_sandbox=workspace-write\n"
                            "malformed line\n")
            rows = ce.registry_rows(jobs)
        self.assertEqual(rows, [{"status": "done", "slug": "hb-owner-reg-report-owner",
                                 "worker_type": "owner", "attempt_id": "att-1",
                                 "runtime_sandbox": "workspace-write"}])
        self.assertEqual(ce.last_json_object('card text\n{"a": 1}\n{"b": 2}\ntrailer'), {"b": 2})
        self.assertEqual(ce.last_json_object("no json"), {})


class DelinkTest(unittest.TestCase):
    def test_only_links_into_the_measured_tree_become_copies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            (source / "plugins").mkdir(parents=True)
            (source / "hooks.json").write_text("{}", encoding="utf-8")
            (source / "plugins" / "p.js").write_text("x", encoding="utf-8")
            outside = root / "outside.json"
            outside.write_text("{}", encoding="utf-8")
            codex = root / "codex"
            codex.mkdir()
            (codex / "hooks.json").symlink_to(source / "hooks.json")
            (codex / "other.json").symlink_to(outside)
            (codex / "plugins").symlink_to(source / "plugins")
            env = {"CODEX_HOME": str(codex), "XDG_CONFIG_HOME": str(root / "xdg")}
            original = hb.SOURCE
            hb.SOURCE = source
            try:
                changed = ce.delink_config(env)
            finally:
                hb.SOURCE = original
            self.assertFalse((codex / "hooks.json").is_symlink())
            self.assertTrue((codex / "other.json").is_symlink())
            self.assertFalse((codex / "plugins").is_symlink())
            self.assertEqual((codex / "plugins" / "p.js").read_text(encoding="utf-8"), "x")
            (codex / "hooks.json").write_text('{"changed": 1}', encoding="utf-8")
            self.assertEqual((source / "hooks.json").read_text(encoding="utf-8"), "{}")
            self.assertEqual(len(changed), 2)


def _record(index, text):
    return {"main_index": index, "text": text, "last_kind": "tool", "last_text": text,
            "protocol": "responses", "at": index, "reply": {"text": "done", "shell": None},
            "main": True}


class _Run:
    """Only the measured inputs of drive() are fixed; the verdict code is real."""

    harness = "codex"

    def __init__(self):
        self.evidence, self.notes, self.rows = {}, [], [_record(0, "initial user turn")]

    def prompt(self, text):
        return True

    def wait_requests(self, *args):
        return True

    def wait_idle(self, *args):
        return len(self.rows)

    def main_requests(self):
        return self.rows

    def note(self, text):
        self.notes.append(text)


class OracleTest(unittest.TestCase):
    """Deliberately broken inputs must not pass (PR #1458 review, oracle-probe)."""

    def burst(self, kind):
        scenario, run, items = ce.ReportBurstScenario(), _Run(), []

        def notify(_run, _sid, values):
            items.extend(values)
            return [str(i) for i in range(20)]

        def flow(*args, **kwargs):
            if kind == "whole":
                text = "\n".join(x["text"] for x in items)
            elif kind == "acked_missing_tail":
                text = "\n".join(x["text"] for x in items[:-1])
            else:
                text = "\n".join(scenario.tails)
            run.rows.append(_record(1, text))
            return {"before": 1, "woken_without_prompt": 0, "typed_rounds": [20]}
        with patch.object(cb, "session_id", return_value="root"), \
                patch.object(ce, "notify", side_effect=notify), \
                patch.object(ce, "notice_states", return_value=["acked"] * 20), \
                patch.object(ce, "prompt_until", side_effect=flow):
            return scenario.drive(run), run.evidence

    def test_burst_counts_whole_bodies_not_tail_markers(self):
        self.assertEqual(self.burst("whole")[0], "pass")
        self.assertEqual(self.burst("acked_missing_tail")[0], "fail")
        verdict, ev = self.burst("tail_tokens_only")
        self.assertEqual(verdict, "fail")
        self.assertEqual((ev["seen"], ev["bodies_seen"]), (20, 0))
        self.assertEqual(len(ev["tail_without_body"]), 20)

    def test_the_model_reads_the_file_a_long_message_names_once(self):
        answer = ce.ReportBurstScenario().script(None)
        told = "Preview only; do not act on it:\nRead the complete original before acting: `/s/payloads/a b.txt`\nThe original"
        first = answer({"text": told, "main_index": 1}, [])
        self.assertEqual(first.shell, "cat '/s/payloads/a b.txt'")
        # A file that is gone, or without the body, leaves the body unseen, and its notice reads as lost (`burst` above).
        self.assertIsNone(answer({"text": told + "\ncat: no such file", "main_index": 2},
                                 [{"reply": {"shell": "cat /s/payloads/a b.txt"}}]).shell)
        self.assertIsNone(answer({"text": "a plain notice", "main_index": 1}, []).shell)

    def test_a_pane_that_echoes_its_command_is_not_an_exited_tui(self):
        pane = ce.HerdrPane.__new__(ce.HerdrPane)
        pane.started = True
        for screen, alive in (("$ claude; echo HEARTING-SCENARIO-TUI-EXIT=$?\nready", True),
                              ("$ claude; echo HEARTING-SCENARIO-TUI-EXIT=$?\nHEARTING-SCENARIO-TUI-EXIT=1\n$", False),
                              ("HEARTING-SCENARIO-TUI-EXIT=0", False)):
            pane.screen = lambda screen=screen: screen
            self.assertIs(pane.alive(), alive, screen)

    def test_body_match_ignores_whitespace_reflow(self):
        requests = [{"main_index": 0, "text": "- burst 0: A  b\n c TAIL (x)"}]
        self.assertEqual(ce.seen_bodies(requests, ["A b c TAIL", "A b TAIL"]), {0})

    def subsession(self, kind):
        scenario, run = ce.SubsessionCompletionScenario(), _Run()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run.home = SimpleNamespace(root=root)
            registered = "child" if kind.startswith("sub") else "root"
            (root / "hb_fx_state.json").write_text(json.dumps(
                {"harness": "codex", "session_id": registered}))
            run.rows = [_record(0, scenario.main), _record(1, scenario.sub + " HB-REGISTERED")]

            def helper(_run, command):
                if command == "complete":
                    who = scenario.sub if kind.startswith("sub") else scenario.main
                    run.rows.append(_record(2, f"{who} {scenario.attempt} completion"))
                    if kind != "main_wake_no_next":
                        run.rows.append(_record(3, f"{who} {scenario.NEXT}-42"))
                    if kind == "sub_wake_relayed":
                        run.rows.append(_record(4, f"{scenario.main} {scenario.attempt} relayed"))
                        run.rows.append(_record(5, f"{scenario.main} {scenario.NEXT}-42"))
                return {"command": command}
            with patch.object(cb, "session_id", return_value="root"), \
                    patch.object(ca, "_helper", side_effect=helper), \
                    patch.object(ce.time, "sleep"), \
                    patch.object(ce, "wait_for", side_effect=lambda fn, *a, **kw: fn()):
                return scenario.drive(run), run.evidence

    def test_subsession_passes_only_when_the_root_receives_and_acts(self):
        self.assertEqual(self.subsession("main_wake_next_ran")[0], "pass")
        self.assertEqual(self.subsession("main_wake_no_next")[0], "fail")
        verdict, ev = self.subsession("sub_wake_next_ran")
        self.assertEqual(verdict, "fail")
        self.assertEqual((ev["woken_thread"], ev["root_received"]), ("sub", False))
        verdict, ev = self.subsession("sub_wake_relayed")
        self.assertEqual(verdict, "pass")
        self.assertTrue(ev["root_next_action_ran"])

    def herdr(self, agent, header="[3a] opencode"):
        scenario, run = ce.HerdrPeerPromptScenario(), _Run()
        run.harness = "opencode"
        run.fixture = SimpleNamespace(requests=[])
        run.home = SimpleNamespace(env={}, workspace=Path("/tmp"))
        run.herdr = {"session": "private-fake"}

        def herdr(*args, **kwargs):
            payload = ([{"pane_id": "w1:p1", "agent": agent, "agent_status": "idle"}]
                       if args[:2] == ("agent", "list") else
                       {"result": {"pane": {"display_agent": header, "title": header}}}
                       if args[:2] == ("pane", "get") else {})
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        run.tui = SimpleNamespace(pane="w1:p1", settle=lambda *a: True,
                                  screen=lambda: "composer empty", herdr=herdr)
        fake = SimpleNamespace(run=lambda *a, **kw: SimpleNamespace(
            returncode=0, stdout="prompted=queued", stderr=""))
        with patch.object(cb, "session_id", return_value="root"), \
                patch.object(cb, "first_with", return_value=1), \
                patch.object(ce.time, "sleep"), \
                patch.object(ce, "wait_for", side_effect=lambda fn, *a, **kw: fn()), \
                patch.object(scenario, "source_changed", return_value=False), \
                patch.object(ce, "subprocess", fake):
            return scenario.drive(run), run.evidence

    def test_herdr_detection_needs_the_launched_harness(self):
        self.assertEqual(self.herdr("opencode")[0], "pass")
        for wrong in ("codex", None):
            verdict, ev = self.herdr(wrong)
            self.assertEqual((verdict, ev["verdict_detection"]), ("fail", "fail"), wrong)

    def test_herdr_pane_header_must_read_number_and_harness_in_both_fields(self):
        verdict, ev = self.herdr("opencode", "[3a] opencode summary")
        self.assertEqual((verdict, ev["verdict_header"]), ("pass", "pass"))
        self.assertEqual(self.herdr("opencode", "[b0] \u2691 opencode")[0], "pass")
        for header in (None, "opencode", "[3a] claude", "[3] opencode"):
            verdict, ev = self.herdr("opencode", header)
            self.assertEqual((verdict, ev["verdict_header"], ev["verdict_detection"]),
                             ("fail", "fail", "pass"), header)


class SourceGuardTest(unittest.TestCase):
    """The real prepare() on a linked dummy source (PR #1458 review, source-write-probe)."""

    def test_prepare_writes_no_linked_source_file(self):
        real_run = subprocess.run
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            env = {"PATH": "/usr/bin:/bin", "HOME": str(root / "home"),
                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                   "GIT_AUTHOR_NAME": "F", "GIT_AUTHOR_EMAIL": "f@example.invalid",
                   "GIT_COMMITTER_NAME": "F", "GIT_COMMITTER_EMAIL": "f@example.invalid"}

            def git(*args):
                return real_run(["git", "-C", str(source), *args], env=env, text=True,
                                capture_output=True, check=True).stdout
            git("init", "-q")
            target = source / "settings.json"
            target.write_text("{}\n")
            git("add", ".")
            git("commit", "-qm", "fixture")
            claude, codex, config = root / "claude", root / "codex", root / "config"
            for folder in (claude, codex, config, root / "home"):
                folder.mkdir()
            (claude / "settings.json").symlink_to(target)
            initial = target.read_bytes()
            run = SimpleNamespace(harness="claude", evidence={}, home=SimpleNamespace(
                env={**env, "CLAUDE_CONFIG_DIR": str(claude), "CODEX_HOME": str(codex),
                     "XDG_CONFIG_HOME": str(config)},
                workspace=root, configure_model=lambda: None))
            scenario = ce.HerdrPeerPromptScenario()

            def harmless(argv, **kw):
                if argv and argv[0] == "git":
                    return real_run(argv, **kw)
                return subprocess.CompletedProcess(argv, 0, "{}", "")
            fake = SimpleNamespace(run=harmless, DEVNULL=subprocess.DEVNULL,
                                   TimeoutExpired=subprocess.TimeoutExpired,
                                   Popen=lambda *a, **kw: SimpleNamespace(pid=-999,
                                                                          poll=lambda: 0))
            try:
                with patch.object(hb, "SOURCE", source), \
                        patch.object(ce, "real_herdr", return_value="/bin/true"), \
                        patch.object(ce, "subprocess", fake), \
                        patch.object(ce, "wait_for", return_value=True):
                    scenario.prepare(run)
                    changed = scenario.source_changed(run)
                    self.assertEqual(target.read_bytes(), initial)
                    self.assertFalse(changed)
                    self.assertFalse((claude / "settings.json").is_symlink())
                    self.assertTrue(json.loads((claude / "settings.json").read_text())
                                    ["promptSuggestionEnabled"])
                    # A second edit to an already-dirty file is still a change.
                    target.write_text("{\"a\": 1}\n")
                    dirty = ce.source_status()
                    target.write_text("{\"a\": 2}\n")
                    self.assertNotEqual(ce.source_status(), dirty)
            finally:
                if scenario.scratch:
                    shutil.rmtree(scenario.scratch, ignore_errors=True)


class RegistrationTest(unittest.TestCase):
    def test_every_scenario_is_loaded_and_names_its_register_row(self):
        hb._load_extra()
        for cls in ce.SCENARIOS:
            self.assertIn(cls.name, hb.SCENARIOS)
            self.assertRegex(ce.PG[cls.name], r"^PG-\d+(,PG-\d+)*$")
        self.assertEqual(set(ce.PG), {cls.name for cls in ce.SCENARIOS})

    def test_headless_scenario_skips_the_terminal(self):
        self.assertFalse(ce.OwnerPublishScenario.needs_tui)
        self.assertTrue(ce.QuotedPeerFromScenario.needs_tui)
        tui = hb.Scenario().make_tui(
            type("R", (), {"home": type("H", (), {"env": {}, "workspace": Path("/tmp")})()})(),
            Path("/tmp"), ["true"])
        try:
            self.assertIsInstance(tui, hb.PrivateTui)
        finally:
            tui.stop()

    def test_list_includes_the_new_scenarios(self):
        done = subprocess.run([sys.executable, str(Path(__file__).with_name(
            "harness_behavior_scenarios.py")), "--list"], text=True, capture_output=True,
            timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(done.returncode, 0, done.stderr)
        for cls in ce.SCENARIOS:
            self.assertIn(cls.name + "\t", done.stdout)



class RedirectRequestTest(unittest.TestCase):
    """`subagent-redirect`: which requests are a native subagent's own."""

    def native(self, last, text=None, kind="user"):
        import harness_behavior_cases_subagent_redirect as sr
        scenario = sr.SubagentRedirectScenario()
        answer = scenario.script(SimpleNamespace(harness="codex"))
        values = {"sub": f"{scenario.sub}-light", "main": f"{scenario.main}-light", "question": sr.QUESTION}
        last = last.format(**values)
        answer({"text": (text or "{main}\n").format(**values) + last, "last_text": last, "last_kind": kind, "at": 1.0,
                "main_index": 2}, [])
        return len(scenario.native)

    def test_a_forked_subagent_counts_and_a_notice_that_names_the_work_does_not(self):
        self.assertEqual(self.native("{sub}: {question}"), 1)                        # a fork: the parent's history before it
        self.assertEqual(self.native("{sub}: {question}", text="a fresh prompt\n"), 1)
        self.assertEqual(self.native("Hearting notice — Work done: {sub}: where does…\nAnswer: x"), 0)
        self.assertEqual(self.native("{main} hand the lookup to a subagent"), 0)

    def test_an_answer_that_never_came_back_still_fails(self):
        import harness_behavior_cases_subagent_redirect as sr
        scenario = sr.SubagentRedirectScenario()
        row = {"model_profile": "light", "harness": "codex", "status": "done"}
        ev = {"row": row, "refusal": sr.STARTED, "notice": f"Answer: … ({scenario.nonce})"}
        run = SimpleNamespace(harness="codex")
        self.assertEqual(scenario.verdict(run, ev, [row], [{"at": 1}]), "pass")
        self.assertEqual(scenario.verdict(run, ev, [row], None), "fail")             # no notice reached the session
        self.assertEqual(scenario.verdict(run, dict(ev, notice="no answer here"), [row], [{"at": 1}]), "fail")
        scenario.native.append((1.0, "light"))
        self.assertEqual(scenario.verdict(run, ev, [row], [{"at": 1}]), "fail")      # the native one ran too


class ExploreInOwnerVerdictTest(unittest.TestCase):
    """`unit-route-explore-in-owner` names the regression it catches (the leg refused as a non-owner start,
    `owner-route-binding-tuple-invalid`, with no row written) as `fail`, not `inconclusive`."""

    def drive(self, *, base_verdict, rows, requests, bound=True):
        scenario = cx.ExploreInOwnerScenario()
        scenario.parent_file, scenario.parent = ("/x/route.json", {"route_hash": "h"}) if bound else ("", {})
        notes = []
        run = SimpleNamespace(evidence={}, note=notes.append, main_requests=lambda: requests)
        scenario.unit_rows = lambda: rows
        with patch.object(cx.ExploreScenario, "drive", return_value=base_verdict):
            return scenario.drive(run), notes

    def test_the_refusal_in_the_sessions_tool_output_with_no_row_is_a_fail(self):
        tool = {"text": "", "last_kind": "tool",
                "last_text": "capability-route: owner-route-binding-tuple-invalid: route node requires owner"}
        verdict, notes = self.drive(base_verdict="inconclusive", rows=[], requests=[tool])
        self.assertEqual(verdict, "fail")
        self.assertIn("owner-route-binding-tuple-invalid", notes[0])

    def test_no_refusal_in_the_output_stays_inconclusive(self):
        quiet = {"text": "", "last_kind": "tool", "last_text": "something else"}
        self.assertEqual(self.drive(base_verdict="inconclusive", rows=[], requests=[quiet])[0], "inconclusive")
        # The reason named only in a prompt (not in what the tool returned) is not the session's refusal.
        said = {"text": "owner-route-binding-tuple-invalid", "last_kind": "user", "last_text": "owner-route-binding-tuple-invalid"}
        self.assertEqual(self.drive(base_verdict="inconclusive", rows=[], requests=[said])[0], "inconclusive")

    def test_a_row_means_the_start_was_not_refused_and_other_verdicts_are_untouched(self):
        tool = {"text": "", "last_kind": "tool", "last_text": "owner-route-binding-tuple-invalid"}
        self.assertEqual(self.drive(base_verdict="inconclusive", rows=[{"status": "open"}], requests=[tool])[0], "inconclusive")
        self.assertEqual(self.drive(base_verdict="pass", rows=[{"status": "done"}], requests=[])[0], "pass")
        self.assertEqual(self.drive(base_verdict="fail", rows=[], requests=[tool])[0], "fail")
        self.assertEqual(self.drive(base_verdict="pass", rows=[{"status": "done"}], requests=[], bound=False)[0], "inconclusive")


if __name__ == "__main__":
    unittest.main()
