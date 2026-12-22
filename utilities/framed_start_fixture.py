"""Shared setup of the framed_start suites: a framed route whose two frames are done.

Real compose, route files, producer cycles, completion/close/finalize code and a real record on
disk. Controlled here: the two frame markers (their gate), the registered launch (a fake `run`
that registers one row like the selector does), and the readiness probe (fixed evidence).
"""
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

# The card screens these tests compare are Korean and UI text defaults to English,
# so this suite declares the Korean operator language itself (tools/i18n/ui_text.py).
os.environ["FLEET_NOW_LANG"] = "Korean"

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools"))
from split_module_fixture import patch_split, split_patch  # noqa: E402


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


F = _load("framed_route_for_framed_start", "framed_route.test.py")
T, R, P, L = F.T, F.R, F.P, F.L
import route_plan as RP  # noqa: E402
import work_start as W  # noqa: E402
import frame_interview as FI  # noqa: E402
import dispatch_contract as D  # noqa: E402
from route_parent_close import owner_continuation_processes as REAL_OWNER_OBSERVATION  # noqa: E402


def owner_observation(meta, jobs):
    """Observe the fake launch row; exact PID fixtures keep the real observer."""
    if meta.get("pid"):
        return REAL_OWNER_OBSERVATION(meta, jobs)
    status = W._rows(jobs).get(meta.get("attempt_id"), ("done", {}))[0]
    return D.ProcessQuiescence("live" if status in {"open", "running"} else "quiescent",
                               "fixture-observation"), []


# `StartBase` replaces `R.proposal_readiness` with a fixture; the real function stays reachable here.
REAL_PROPOSAL_READINESS = R.proposal_readiness


DIRECT = {"capability": "autopilot-code", "shape": "direct", "why": "one small edit"}


CODE_STAGED = {"capability": "autopilot-code", "mode": "dev", "shape": "staged",
               "graph": ["plan", "execute", "test", "report"], "why": "a bug with a test"}


LAB_SETUP = {"capability": "autopilot-lab", "mode": "setup", "shape": "staged",
             "graph": ["scaffold", "smoke", "full-run", "run-verify", "handoff"]}


ROUTE_LABELS = ("예, 이 경로로 진행", "아니요, 다르게 할게요")


def brief(legs, *, summary="Do the work", approvals=None, section=True, tail="", later=None):
    """A direction brief whose section 8 carries one route_proposal_v1 block."""
    body = {"summary": summary, "legs": legs}
    if later:
        body["later"] = later
    if approvals:
        body["entry_approvals"] = approvals
    import yaml
    text = yaml.safe_dump({"route_proposal_v1": body}, sort_keys=False, allow_unicode=True)
    head = "---\nstatus: framed\n---\n\n## 1. Problem\n\nx\n\n## 7. Questions\n\nnone\n\n"
    if not section:
        return head + "## 8. Something else\n\nnothing\n"
    return head + "## 8. 경로 조립 제안\n\n```yaml\n" + text + "```\n" + tail


def question(qid, *, kind="yes-no", topic=None, labels=("네", "아니요"), approves=None):
    """`approves` is the index of the option that approves (an approval question carries exactly one)."""
    return {"id": qid, "topic": topic or qid, "question": f"{qid}?", "kind": kind,
            "options": [{"label": label, "means": label, **({"approves": True} if at == approves else {})}
                        for at, label in enumerate(labels)],
            "recommended": 0, "why": "only you can say"}


class StartBase(F.EndingBase):
    """A framed route whose two frames are done, with hooks for briefs, interview and first leg."""

    def setUp(self):
        super().setUp()
        self.leg_calls = []
        self.fault = None
        W._ROUTE_MODULE = R
        self.addCleanup(setattr, W, "_ROUTE_MODULE", None)
        self.addCleanup(setattr, W, "FAULT_HOOK", None)
        patch = mock.patch.object(R, "proposal_readiness", create=False, side_effect=self.readiness)
        patch.start()
        self.addCleanup(patch.stop)
        real_prepare = R.prepare_isolated_worktree

        def prepare_fixture(cwd, slug, **kwargs):
            target, repository = str(Path(cwd).resolve()), str(R.ROOT.resolve())
            if os.path.commonpath([target, repository]) == repository:
                return {"state": "skipped", "reason": "fixture-cwd-is-not-a-git-allocation-target"}
            return real_prepare(cwd, slug, **kwargs)

        patch = mock.patch.object(R, "prepare_isolated_worktree", side_effect=prepare_fixture)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(W, "_recorded_interview", side_effect=lambda route, jobs: (self.interview, self.answers))
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(W, "default_parent_session_id", return_value="parent")
        patch.start()
        self.addCleanup(patch.stop)
        self.interview = self.answers = None
        patch = mock.patch("route_parent_close.owner_continuation_processes", side_effect=owner_observation)
        patch.start()
        self.addCleanup(patch.stop)
        self.set_briefs(DIRECT, DIRECT)
        self.set_interview({"legs": [DIRECT]})

    def readiness(self, frame_route, jobs):
        return {"tuples": [T.nested("claude", "codex")], "candidates": T.registered_headless()["candidates"]}

    # -- fixtures --------------------------------------------------------------------------
    def set_briefs(self, first, second, **kw):
        for node, leg in zip(F.FRAME_IDS, (first, second)):
            text = leg if isinstance(leg, str) else brief(leg if isinstance(leg, list) else [leg], **kw)
            (self.output / "shards" / node / "direction-brief.md").write_text(text, encoding="utf-8")

    def set_interview(self, proposal, *, choice=0, route_choice=None, extra_questions=(), summary="Do the work",
                      approval_choice=None):
        """An interview carrying `route_proposals` for `proposal` and the answers to it."""
        proposal = {"summary": summary, "entry_approvals": [], **proposal}
        questions = [question("route", labels=ROUTE_LABELS), *extra_questions]
        self.interview = {
            "schema": FI.SCHEMA, "route_id": self.route["route_id"], "round": 1, "questions": questions,
            "route_proposals": {"question": "route", "by_option": {ROUTE_LABELS[0]: proposal}}}
        given = {"route": {"choice": choice if route_choice is None else route_choice, "note": ""}}
        for extra in extra_questions:
            given[extra["id"]] = {"choice": 0 if approval_choice is None else approval_choice, "note": ""}
        self.answers = {"schema": FI.ANSWERS_SCHEMA, "route_id": self.route["route_id"], "round": 1,
                        "actor_kind": "user", "understanding_confirmed": True, "correction": "", "answers": given}

    def fake_run(self, command, **kwargs):
        """The selector admits the first leg's owner: one registered row."""
        self.leg_calls.append(command)
        value = lambda flag: command[command.index(flag) + 1]
        route = json.loads(Path(value("--route-evidence")).read_text(encoding="utf-8"))
        meta = {"attempt_id": value("--attempt-id"), "parent_sid": "parent", "launch_started": "1",
                "worker_type": "owner", "dispatch_depth": "1", "route_id": route["route_id"],
                "route_hash": route["route_hash"], "owner_route_id": route["route_id"],
                "owner_route_hash": route["route_hash"],
                "parent_completion_delivery": "codex-managed-gateway"}
        with self.jobs.open("a") as stream:
            stream.write("now\topen\t12\tparent\ttask\t" + ",".join(k + "=" + v for k, v in meta.items()) + "\n")
        return subprocess.CompletedProcess(command, 0, "registered=1 started=1 child_spawned=1\n", "")

    def settle(self, **kw):
        kw.setdefault("run", self.fake_run)
        with mock.patch.object(W, "join_selected_attempts", return_value={"state": "timeout", "children": []}), \
                mock.patch.object(W, "parent_next", return_value=("end-turn", "fixture", "")):
            return super().settle(**kw)

    # -- reads -----------------------------------------------------------------------------
    def record(self):
        return RP.read_record(self.record_path())

    def leg_routes(self):
        return sorted(p for p in (self.root / ".runtime" / "routes").glob("rt-*.json")
                      if re.fullmatch(r"rt-[0-9a-f]{16}\.json", p.name) and p.stem != self.route["route_id"])

    def registry_rows(self):
        return [line for line in self.jobs.read_text().splitlines() if line.strip()]

    def finish_leg(self, route, route_file):
        """What a finished leg leaves behind: its proven-closed route and its sealed producer cycle."""
        if not any(r.get("route_id") == route["route_id"] for r in P.list_cycle_records(self.root)):
            self.begin_cycle(route_file)           # a registered owner opens its own cycle when it starts
        self.close(route, route_file)
        record = next(r for r in P.list_cycle_records(self.root) if r.get("route_id") == route["route_id"])
        output = Path(P.cycle_dir(self.root, record["campaign_id"], record["cycle_id"], record)) / "artifacts/documents/done.md"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("done\n", encoding="utf-8")
        P.finalize(self.root, cycle_id=record["cycle_id"], state="completed")
        return record["cycle_id"]


class SourceRepoStartBase(StartBase):
    """A framed route over a real primary checkout with a bare origin that moved ahead of it."""

    def setUp(self):
        self.source_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.source_tmp.cleanup)
        base = Path(self.source_tmp.name)
        self.primary = base / "repo"
        self.origin = base / "origin.git"
        self.writer = base / "writer"
        git = lambda cwd, *args: subprocess.run(
            ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()
        git(base, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(base, "init", "-q", "-b", "main", str(self.primary))
        git(self.primary, "config", "user.name", "Fixture")
        git(self.primary, "config", "user.email", "fixture@example.test")
        (self.primary / "base.txt").write_text("base\n", encoding="utf-8")
        git(self.primary, "add", "base.txt")
        git(self.primary, "commit", "-qm", "base")
        git(self.primary, "remote", "add", "origin", str(self.origin))
        git(self.primary, "push", "-q", "-u", "origin", "main")
        git(self.primary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "commit", "--allow-empty", "-qm", "primary-only")
        git(base, "clone", "-q", str(self.origin), str(self.writer))
        git(self.writer, "config", "user.name", "Fixture")
        git(self.writer, "config", "user.email", "fixture@example.test")
        (self.writer / "remote-tip.txt").write_text("remote tip\n", encoding="utf-8")
        git(self.writer, "add", "remote-tip.txt")
        git(self.writer, "commit", "-qm", "remote tip")
        git(self.writer, "push", "-q", "origin", "main")
        self.remote_sha = git(self.writer, "rev-parse", "HEAD")
        (self.primary / "base.txt").write_text("staged\n", encoding="utf-8")
        git(self.primary, "add", "base.txt")
        (self.primary / "base.txt").write_text("unstaged\n", encoding="utf-8")
        (self.primary / "untracked.txt").write_text("preserve\n", encoding="utf-8")
        self.probe_cwds = []
        self.primary_before = self.primary_fingerprint()
        super().setUp()
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})

    def compose(self, **kwargs):
        kwargs["cwd"] = self.primary
        kwargs["dispatch_evidence"] = {"tuples": [
            {**T.nested("claude", "codex"), "checked_worktree": str(self.primary.resolve())}]}
        return super().compose(**kwargs)

    def readiness(self, frame_route, jobs):
        cwd = str(Path(frame_route["cwd"]).resolve())
        self.probe_cwds.append(cwd)
        row = {**T.nested("claude", "codex"), "checked_worktree": cwd}
        return {"tuples": [row], "candidates": T.registered_headless()["candidates"]}

    def primary_fingerprint(self):
        git = lambda *args: subprocess.run(
            ["git", "-C", str(self.primary), *args], check=True, capture_output=True, text=True).stdout.strip()
        return (git("rev-parse", "HEAD"), git("branch", "--show-current"), git("write-tree"),
                git("diff", "--binary"), git("diff", "--cached", "--binary"), git("--no-optional-locks", "status", "--porcelain"),
                (self.primary / "base.txt").read_bytes(), (self.primary / "untracked.txt").read_bytes())


class PinnedStartBase(StartBase):
    """A framed route composed with the pins the CLI would seal (`--pin` after `_filter_top_pins`)."""

    PINS = ["owner=claude", "worker=claude:sonnet@high", "frame=claude"]
    OWNER_HARNESS = "claude"

    def compose(self, **kw):
        pins, _ = R._filter_top_pins(R._parse_selection_pins(self.PINS))
        kw.setdefault("selection_pins", pins)
        kw.setdefault("work_request", {"text": "Decide how to do this", "owner_harness": self.OWNER_HARNESS})
        return super().compose(**kw)

    def pins_sealed_on_frame(self):
        return {k: v for k, v in self.route["selection_pins"].items() if k != "contract_version"}


def full_brief(legs, *, questions="없음. 범위와 방향은 요청으로 정해졌다.", **kw):
    """A brief with the sections the interview brief is drafted from, and section 7 as given."""
    return brief(legs, **kw).replace(
        "## 7. Questions\n\nnone\n",
        "## 4. Direction Verdict\n\nGo direct.\n\n## 5. Hotfix Boundary\n\nNo shortcut.\n\n"
        "## 7. Questions\n\n" + questions + "\n")


def fixture_git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def checkout_with_origin(base):
    """A primary checkout with its own bare origin, whose default branch is one commit ahead.

    A source-changing leg prepares its worktree from this origin in whichever process runs it,
    never from the checkout running the tests. Returns `(primary, remote tip SHA)`."""
    primary, origin, writer = base / "repo", base / "origin.git", base / "writer"
    identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test")
    fixture_git(base, "init", "-q", "--bare", "-b", "main", str(origin))
    fixture_git(base, "init", "-q", "-b", "main", str(primary))
    (primary / "base.txt").write_text("base\n", encoding="utf-8")
    fixture_git(primary, "add", "base.txt")
    fixture_git(primary, *identity, "commit", "-qm", "base")
    fixture_git(primary, "remote", "add", "origin", str(origin))
    fixture_git(primary, "push", "-q", "origin", "main")
    fixture_git(base, "clone", "-q", str(origin), str(writer))
    (writer / "remote-tip.txt").write_text("remote tip\n", encoding="utf-8")
    fixture_git(writer, "add", "remote-tip.txt")
    fixture_git(writer, *identity, "commit", "-qm", "remote tip")
    fixture_git(writer, "push", "-q", "origin", "main")
    return primary, fixture_git(writer, "rev-parse", "HEAD")


class OwnCheckout:
    """Mixin: the frame sits in its own checkout with its own origin, so real worktree preparation,
    in this process or a child one, happens there and never in the checkout running the tests."""

    def setUp(self):
        source = tempfile.TemporaryDirectory()
        self.addCleanup(source.cleanup)
        self.primary, self.remote_sha = checkout_with_origin(Path(source.name))
        self.primary_head = fixture_git(self.primary, "rev-parse", "HEAD")
        super().setUp()

    def compose(self, **kwargs):
        kwargs["cwd"] = self.primary
        kwargs["dispatch_evidence"] = {"tuples": [
            {**T.nested("claude", "codex"), "checked_worktree": str(self.primary.resolve())}]}
        return super().compose(**kwargs)
