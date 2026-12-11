"""12-11 (the person: "그 gpu 잡으면 물음표로 뜨는 세션이 너무 많아" / "resources도 떴다가 사라졌다가 그러네 애초에"; of the design, "[?] 대신 그냥
아무것도 띄우지마").

RESOURCES puts a session's Fleet number (``[0f]``) on a GPU a Hearting session holds, and nothing on one whose holder is no session (a
user service, a program outside any session) or is not known: no ``[?]``, no name. A host whose GPU values were not read has its one word
why in place of ``?`` groups (``읽기 못 함(드라이버)``). Short of rows the section no longer leaves the panel: its head keeps one summary row
to the end (``RESOURCES  GPU 3/10 쓰는 중 · [0f]``; the GPUs outside sessions are not counted apart). Behind it: a resumed session holds
its GPU by any of its ids, a session with no panel by the number Fleet's tag registry holds for it, a sample is drawn for the producer's
real cycle (not 150 s), and a late or failed round keeps the last good sample (and the collector's own 40 s bound). The three harnesses'
panels draw the same box. Every host, session and program here is fictional.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools"), str(ROOT)]

NOW = 1_800_000_000.0


def proc(pid, owner=None):
    """A GPU process of the compute-host probe; ``owner``: ``(harness, session id)`` of the session that runs it, else none."""
    out = {"pid": pid, "process_name": "python", "used_memory_mib": 2048, "elapsed_s": 600}
    if owner:
        out["session_owner"] = {"kind": "session", "harness": owner[0], "id": owner[1]}
    return out


def card(i, util, used, processes=(), total=49152):
    return {"index": i, "name": "RTX 6000 Ada", "utilization_gpu_pct": util, "memory_used_mib": used, "memory_total_mib": total,
            "processes": list(processes)}


# Two fictional servers: atlas (one GPU a session holds, one a program outside any session holds) and birch, whose driver does not match
# its library (its GPUs read from /proc: no use or memory; one held outside any session).
def sample(atlas=None, birch=None):
    return {"configured": True, "observed_at": NOW, "hosts": [
        {"host": "atlas", "self": False, "reachable": True, "cpu_utilization_pct": 12.0, "cpu_count": 8, "memory_used_mib": 4096,
         "memory_total_mib": 16384, "gpus": atlas if atlas is not None else [
             card(0, 23, 2048, [proc(11, ("claude", "sid-0f"))]), card(1, 0, 9216, [proc(12)])]},
        {"host": "birch", "self": False, "reachable": True, "cpu_utilization_pct": 5.0, "cpu_count": 8, "memory_used_mib": 1024,
         "memory_total_mib": 16384,
         "gpu_status": {"code": "nvml-driver-mismatch", "library_version": "1.2", "module_version": "1.1", "reboot_required": True,
                        "running_count": 1, "summary": "x"},
         "gpus": birch if birch is not None else [
             {"index": 0, "name": None, "utilization_gpu_pct": None, "memory_used_mib": None, "memory_total_mib": None,
              "processes": [proc(21)], "observation_source": "proc-device-fd+maps"},
             {"index": 1, "name": None, "utilization_gpu_pct": None, "memory_used_mib": None, "memory_total_mib": None,
              "processes": [], "observation_source": "proc-device"}]},
    ]}


def index(**sessions):
    """The pass's session records (``tag: info``) as ``live._session_records`` keeps them: ``tag=(harness, id, *aliases)``."""
    return {tag: {"sid": ids[1], "ids": tuple(ids[1:]), "session": {"harness": ids[0]}} for tag, ids in sessions.items()}


def view(snapshot=None, records=None, tags=None):
    """The producer's ``resources`` view of ``snapshot``, the tag registry answering ``tags`` (``{(harness, id): tag}``)."""
    import human_wait_state
    from tools.fleet import session_tags
    answer = lambda h, s: (tags or {}).get((h, s))  # noqa: E731
    with mock.patch.object(session_tags, "assigned_tag", answer), \
            mock.patch.object(session_tags, "assigned_tags", lambda: answer, create=True):
        return human_wait_state.resources_view(snapshot or sample(), NOW, records if records is not None else index(**{"0f": ("claude", "sid-0f")}))


def styled(parts):
    from fleet import palette
    return [{"text": text, **palette.style_components(key)} for text, key in parts]


def panel_resources(value, now=NOW):
    """The panel's ``resources`` and ``resources_summary`` as ``session_shell.panel_projection`` sends them."""
    from fleet import session_panel
    rows = [{"host": styled(r["host"]), "stats": [styled(item) for item in r["stats"]],
             "gpus": [{name: styled(parts) for name, parts in g.items()} for g in r["gpus"]],
             "brief": [styled(item) for item in r["brief"]], **({"note": styled(r["note"])} if r.get("note") else {})}
            for r in session_panel.resource_rows(value, now)]
    summary = getattr(session_panel, "resource_summary", None)
    return rows, (styled(summary(value, now)) if summary and rows else [])


NODE = r"""
const path=require('node:path'),fs=require('node:fs');
const view=require(path.join(process.argv[1],'panel-view.cjs'));
const cells=s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0);
const jobs=JSON.parse(fs.readFileSync(0,'utf8'));
process.stdout.write(JSON.stringify(jobs.map(job=>{
  const r=view.render({width:job.width,height:job.height,side:true,model:job.model,state:'idle',harness:job.harness||'claude',frame:0,since:0,
    brief:()=>null,sent:()=>[],cellWidth:cells,configuration:{},resourcesOpen:!!job.open,...(job.tab?{tab:job.tab}:{})});
  return {lines:r.rows.map(row=>row.map(p=>p.text).join(''))};
})));
"""


def paint(jobs):
    done = subprocess.run(["node", "-e", NODE, str(SHELL)], input=json.dumps(jobs), capture_output=True, text=True, timeout=600)
    if done.returncode:
        raise AssertionError(done.stdout + done.stderr)
    return json.loads(done.stdout)


def model(value, **extra):
    from fleet import palette
    rows, summary = panel_resources(value)
    usage = [{"harness": "claude", "parts": styled([("5h ", "dim"), ("9%", "lvl_g"), (" │ ", "dim"), ("7d ", "dim"), ("72%", "lvl_y")])}]
    return {"styles": {key: palette.style_components(key) for key in ("dim", "loc_repo", "lvl_g", "lvl_y", "lvl_r")}, "colors": 256,
            "resources": rows, "resources_summary": summary, "usage": usage, **extra}


_BASE = {}


def readme_base():
    """The README demo's side panel at 44 columns (a route box, questions, messages, usage), its RESOURCES replaced per test."""
    if not _BASE:
        with mock.patch.dict(os.environ):
            from tools.fleet.tests import readme_captures, readme_demo, readme_panel
            readme_captures.isolate()
            snapshot, demo_hosts = readme_demo.snapshot()
            world = readme_panel.World(snapshot, readme_demo.NOW, demo_hosts)
            _BASE["panel"] = readme_panel.projection(world, "claude", readme_panel.API, columns=44, rows=46, side=True)["panel"]
    return _BASE["panel"]


def block(lines):
    """The RESOURCES rows (its head first), without the frame's sides and the trailing blanks; [] where the panel has none."""
    at = next((i for i, line in enumerate(lines) if line.startswith("│ RESOURCES")), None)
    if at is None:
        return []
    end = next((i for i in range(at + 1, len(lines)) if lines[i].startswith("│ USAGE")), len(lines) - 1)
    return [line[2:-1].rstrip() for line in lines[at:end]]


class HoldersTest(unittest.TestCase):
    def setUp(self):
        lang = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"})
        lang.start()
        self.addCleanup(lang.stop)

    def test_a_gpu_no_session_holds_shows_nothing(self):
        """A GPU a session holds has its number; one a program outside any session holds has nothing (no ``[?]``, no name)."""
        value = view()
        atlas = value["hosts"][0]["gpus"]
        self.assertEqual([(g["busy"], g["users"]) for g in atlas], [(True, ["0f"]), (True, [])])
        from fleet import session_panel
        rows = session_panel.resource_rows(value, NOW)
        gpus = rows[0]["gpus"]
        self.assertEqual(gpus[0]["held"], [("[0f]", "loc_repo")])
        self.assertNotIn("held", gpus[1])
        brief = "".join(text for field in rows[0]["brief"] for text, _key in field)
        self.assertNotIn("?", "".join(text for field in session_panel.resource_brief(value["hosts"][0], []) for text, _key in field))
        self.assertNotIn("?", brief)
        drawn = paint([{"model": model(value), "width": w, "height": 40, "open": open_} for w in (44, 76) for open_ in (False, True)])
        for one in drawn:
            shown = "\n".join(block(one["lines"]))
            self.assertIn("[0f]", shown)
            self.assertNotIn("[?]", shown)
        self.assertEqual(block(drawn[0]["lines"])[1], "atlas  0 23% 2/48G [0f]  1  0% 9/48G")

    def test_a_host_whose_gpus_were_not_read_says_why_in_one_word(self):
        """The design: ``birch    읽기 못 함(드라이버)`` folded (in the name column), and on the row under the host open; no ``?`` groups."""
        value = view()
        self.assertEqual(value["hosts"][1].get("unread"), "driver")
        unreachable = view({"configured": True, "observed_at": NOW, "hosts": [
            {"host": "cedar", "self": False, "reachable": False, "detail": "timed out", "gpus": [], "observed_at": NOW}]})
        self.assertEqual(unreachable["hosts"][0].get("unread"), "host")
        folded, opened = paint([{"model": model(value), "width": 44, "height": 40},
                                {"model": model(value), "width": 44, "height": 40, "open": True}])
        self.assertEqual(block(folded["lines"])[1:], ["atlas  0 23% 2/48G [0f]  1  0% 9/48G", "birch  읽기 못 함(드라이버)"])
        rows = block(opened["lines"])
        self.assertIn("  읽기 못 함(드라이버)", rows)
        self.assertFalse([row for row in rows if "?" in row], rows)
        (cedar,), _summary = panel_resources(unreachable)
        self.assertEqual([p["text"] for p in cedar["note"]], ["연결 못 함"])
        # A session that holds a GPU of such a host keeps its number after the word.
        held = view(sample(birch=[{"index": 0, "name": None, "utilization_gpu_pct": None, "memory_used_mib": None, "memory_total_mib": None,
                                   "processes": [proc(31, ("claude", "sid-0f"))], "observation_source": "proc-device-fd+maps"}]))
        (_atlas, birch), _summary = panel_resources(held)
        self.assertEqual("".join(p["text"] for p in birch["note"]), "읽기 못 함(드라이버) [0f]")

    def test_a_resumed_session_holds_its_gpu_by_its_earlier_id(self):
        """A process started before a resume carries the session's earlier id: it is the session's GPU (as its own GPU line reads it)."""
        from fleet.explorer import live
        snap = sample(atlas=[card(0, 23, 2048, [proc(11, ("claude", "sid-before-resume"))]), card(1, 0, 0)])
        records = index(**{"0f": ("claude", "sid-after-resume", "sid-before-resume")})
        with mock.patch.object(live, "_registered_tag", lambda h, s: None):
            _labels, compute = live._host_records({"compute_hosts": snap}, records)
            lines = live._session_gpu_lines({"compute_hosts": snap}, records)
        self.assertEqual(compute[0][5][0][7], ["0f"])
        self.assertIn("0f", lines)                                   # the same session, as its own GPU line already read it

    def test_a_session_with_no_panel_takes_the_number_fleet_holds_for_it(self):
        """The producer reads only the displayed sessions: a headless worker's GPU takes its number from Fleet's tag registry; a program no
        session runs, and a session the registry has no number for, take none."""
        snap = sample(atlas=[card(0, 80, 9216, [proc(11, ("codex", "sid-headless"))]), card(1, 40, 9216, [proc(12, ("claude", "sid-unknown"))]),
                             card(2, 10, 1024, [proc(13)])])
        value = view(snap, records=index(**{"0f": ("claude", "sid-0f")}), tags={("codex", "sid-headless"): "a7"})
        self.assertEqual([g["users"] for g in value["hosts"][0]["gpus"]], [["a7"], [], []])

    def test_a_sample_as_old_as_the_producers_cycle_still_draws(self):
        """While Fleet is closed the producer's own sample reaches the panel up to about 280 s old (a sample a minute, its 40 s round, the
        pass after it and the one after that, 26 to 90 s apart): it is drawn, and only an older one is not."""
        from fleet import session_panel
        value = view()
        for age in (150, 200, 280):
            self.assertTrue(session_panel.resource_rows(value, NOW + age), age)
        self.assertEqual(session_panel.resource_rows(value, NOW + session_panel.RESOURCES_MAX_AGE + 1), [])
        self.assertGreaterEqual(session_panel.RESOURCES_MAX_AGE, 280)

    def test_a_late_or_failed_round_keeps_the_last_good_sample(self):
        """The producer's round has the collector's own 40 s bound, and an error result (a round that timed out) does not replace the last
        good sample; the good one is left beside the cache, so a producer that starts again draws from it at once."""
        import human_wait_state as state
        from tools.fleet.collectors import compute_hosts
        with tempfile.TemporaryDirectory(prefix="rc1211-") as home, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": home, "HOME": home}), \
                mock.patch.object(state, "_resources", {"started": 0.0, "at": 0.0, "snapshot": None, "thread": None, "on": True}), \
                mock.patch.object(state.threading, "Thread", type("Now", (), {
                    "__init__": lambda self, target, **_k: setattr(self, "t", target), "start": lambda self: self.t(),
                    "is_alive": lambda self: False})):
            clock, asked = [NOW], []
            results = [sample(), {"configured": True, "hosts": [], "error": "compute-host probe timed out", "observed_at": NOW}]

            def collect(timeout=None):
                asked.append(timeout)
                return results.pop(0)
            with mock.patch("time.time", lambda: clock[0]), mock.patch.object(compute_hosts, "collect", collect):
                good, at = state._resource_sample(clock[0])
                self.assertEqual((good, at), (sample(), NOW))
                clock[0] = NOW + state.RESOURCE_SAMPLE_S + 1
                again, at_again = state._resource_sample(clock[0])
                self.assertEqual((again, at_again), (sample(), NOW))      # the failed round left the last good sample
                self.assertTrue(state.resources_view(again, at_again, {}))
                self.assertEqual(asked, [compute_hosts.COLLECT_TIMEOUT] * 2)
                self.assertGreaterEqual(compute_hosts.COLLECT_TIMEOUT, 40)
                # A producer that starts again (its module state new) draws the last good sample at once, with no round of its own.
                left = json.loads((state.state_root() / "resource-sample.json").read_text())
                self.assertEqual((left["at"], left["snapshot"]), (NOW, sample()))
                state._resources.update(started=0.0, at=0.0, snapshot=None)
                clock[0] = NOW + 10
                self.assertEqual(state._resource_sample(clock[0]), (sample(), NOW))
                self.assertEqual(len(asked), 2)

    def test_short_of_rows_the_section_keeps_one_summary_row_to_the_end(self):
        """The section gives way first as before (its GPU rows, then its hosts), but its head stays with one summary row: the GPUs in use of
        all and the sessions that hold them (``RESOURCES  GPU 3/10 쓰는 중 · [0f]``), the GPUs outside sessions not counted apart."""
        snap = sample(atlas=[card(0, 23, 2048, [proc(11, ("claude", "sid-0f"))]), card(1, 0, 9216, [proc(12)])] + [card(i, 0, 0) for i in range(2, 8)])
        value = view(snap)
        rows, summary = panel_resources(value)
        base = readme_base()
        heights = range(8, 47)
        jobs = [{"model": {**base, "resources": rows, "resources_summary": summary}, "width": 44, "height": h} for h in heights]
        jobs += [{"model": model(value), "width": w, "height": h} for w in (44, 76) for h in heights]
        seen, stands = set(), {}
        for n, (job, one) in enumerate(zip(jobs, paint(jobs))):
            box = block(one["lines"])
            stands.setdefault(n // len(heights), []).append(bool(box))
            if len(box) == 1:
                seen.add(box[0])
            if not box:
                # Gone only where the frame keeps its rows for the middle (`TAB_MIDDLE`) and has given every other row of its own:
                # USAGE and QUESTIONS went before it.
                self.assertFalse([line for line in one["lines"] if line.startswith(("│ USAGE", "│ QUESTIONS"))], job["height"])
        self.assertEqual(seen, {"RESOURCES  GPU 3/10 쓰는 중 · [0f]"})
        for series in stands.values():
            # Once it stands at a height it stands at every taller one: no height in between drops it.
            first = series.index(True)
            self.assertTrue(all(series[first:]), series)
        self.assertLessEqual(heights[stands[1].index(True)], 14)        # the bare frame: from 14 rows

    def test_the_three_harnesses_draw_the_same_box(self):
        """One renderer for Claude, Codex and OpenCode: the same RESOURCES rows, folded, open and in its one summary row."""
        value = view()
        jobs = [{"model": model(value), "width": w, "height": h, "open": open_, "harness": harness}
                for w in (44, 76) for h in (16, 40) for open_ in (False, True) for harness in ("claude", "codex", "opencode")]
        drawn = paint(jobs)
        for i in range(0, len(drawn), 3):
            boxes = [block(one["lines"]) for one in drawn[i:i + 3]]
            self.assertTrue(boxes[0], jobs[i])
            self.assertEqual(boxes[0], boxes[1], jobs[i])
            self.assertEqual(boxes[0], boxes[2], jobs[i])


def registry(home, rows):
    """Fleet's tag registry in ``home`` (``XDG_STATE_HOME``): ``rows`` ``[(harness, session id, tag)]``, oldest first."""
    path = Path(home) / "agent-fleet/tag-assignments.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "assignments": [
        {"harness": h, "session_id": sid, "tag": tag, "first_seen": NOW - 600 + n, "started_at": NOW - 600 + n, "observation_revision": 0}
        for n, (h, sid, tag) in enumerate(rows)]}), encoding="utf-8")


def users_of(snapshot, records):
    """Each GPU's session numbers as RESOURCES reads them (``tools.fleet.explorer.live._host_records``), the registry the real one."""
    from tools.fleet.explorer import live
    _labels, compute = live._host_records({"compute_hosts": snapshot}, records)
    return [gpu[7] for host in compute for gpu in host[5]]


class ReviewFollowUpTest(unittest.TestCase):
    """12-11, independent review A of #2295: the gaps left in the same request, one test each."""

    def setUp(self):
        home = tempfile.TemporaryDirectory(prefix="rc1211f-")
        self.addCleanup(home.cleanup)
        self.home = home.name
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.home, "HOME": self.home, "FLEET_NOW_LANG": "ko"})
        env.start()
        self.addCleanup(env.stop)

    def test_a_session_with_no_number_yet_holds_no_mark(self):
        """(🟡4) An unconfirmed row (index key ``?1``, `live.PENDING_TAG`) has no number to show: its GPU carries nothing, not ``[?1]``."""
        snap = sample(atlas=[card(0, 30, 4096, [proc(11, ("claude", "sid-new"))]), card(1, 0, 0)])
        self.assertEqual(users_of(snap, index(**{"?1": ("claude", "sid-new")})), [[], [], [], []])
        value = view(snap, records=index(**{"?1": ("claude", "sid-new")}))
        rows, summary = panel_resources(value)
        drawn = json.dumps([rows, summary], ensure_ascii=False)
        self.assertNotIn("[?", drawn)

    def test_a_number_another_row_of_the_pass_wears_is_not_taken_from_the_registry(self):
        """(🟡2) The registry answers a number this pass already shows for another session (a registry changed between the collection
        and this read): the GPU of the session outside the index takes no mark rather than that other session's number."""
        registry(self.home, [("codex", "sid-outside", "a7")])
        snap = sample(atlas=[card(0, 30, 4096, [proc(11, ("codex", "sid-outside"))]), card(1, 0, 0)])
        self.assertEqual(users_of(snap, index(a7=("claude", "sid-shown")))[0], [])
        # A number no row of the pass wears is still taken.
        self.assertEqual(users_of(snap, index(b2=("claude", "sid-shown")))[0], ["a7"])

    def test_a_sessions_own_id_comes_before_another_rows_alias(self):
        """(🟡3) A later row's alias never takes the id another session runs as: the process of ``y`` is ``[a7]`` (y's own row), not the
        ``[0f]`` that lists ``y`` among its earlier ids; the session's own GPU line reads the same."""
        from tools.fleet.explorer import live
        snap = sample(atlas=[card(0, 30, 4096, [proc(11, ("claude", "y"))]), card(1, 0, 0)])
        records = index(a7=("claude", "y"), **{"0f": ("claude", "x", "y")})
        self.assertEqual(users_of(snap, records)[0], ["a7"])
        self.assertEqual(set(live._session_gpu_lines({"compute_hosts": snap}, records)), {"a7"})

    def test_the_registry_is_read_once_a_pass(self):
        """(🟡5) Several sessions outside the index take their numbers from one read of the registry, not one read each."""
        from tools.fleet import session_tags
        registry(self.home, [("codex", "w1", "a1"), ("codex", "w2", "a2"), ("codex", "w3", "a3")])
        snap = sample(atlas=[card(i, 30, 4096, [proc(10 + i, ("codex", "w%d" % (i + 1)))]) for i in range(3)])
        with mock.patch.object(session_tags, "_read", wraps=session_tags._read) as read:
            users = users_of(snap, index(**{"0f": ("claude", "sid-0f")}))
        self.assertEqual(users[:3], [["a1"], ["a2"], ["a3"]])
        self.assertEqual(read.call_count, 1)

    def test_a_reason_this_release_does_not_know_loses_only_that_reason(self):
        """(🟡6) A newer producer's ``unread`` value this release does not know: that host draws without a reason, and the section stays
        (it was dropped whole while two releases were mixed)."""
        import human_wait_state
        value = human_wait_state._valid_resources({"observed_at": NOW, "hosts": [
            {"name": "atlas", "self": False, "cpu": 10, "mem": 20, "gpus": [{"i": 0, "busy": True, "util": 30, "used": 4.0, "total": 48.0, "users": ["0f"]}]},
            {"name": "birch", "self": False, "cpu": 5, "mem": 6, "gpus": [], "unread": "a-later-reason"}]})
        self.assertEqual([h["name"] for h in value.get("hosts", [])], ["atlas", "birch"])
        self.assertNotIn("unread", value["hosts"][1])
        self.assertEqual(view()["hosts"][1].get("unread"), "driver")             # a known reason is kept

    def test_the_age_is_counted_at_the_pass_that_carried_the_sample(self):
        """(🟡1) The panel counts a sample's age at the producer's pass that published it (the projection's ``observed_at``), so a
        projection the panel still shows (fresh, or a late producer's) does not lose RESOURCES first: a projection 170 s old carrying
        a sample 150 s older than itself draws it (320 s by the wall clock); one 301 s older than its projection does not."""
        from fleet import session_panel
        drawn = {}
        with mock.patch.dict(os.environ):
            from tools.fleet.tests import readme_captures, readme_demo, readme_panel
            readme_captures.isolate()
            os.environ["FLEET_NOW_LANG"] = "ko"
            snapshot, demo_hosts = readme_demo.snapshot()
            world = readme_panel.World(snapshot, readme_demo.NOW, demo_hosts)
            base = world.view
            for older in (150, session_panel.RESOURCES_MAX_AGE + 1):
                carried = {"observed_at": readme_demo.NOW - 170 - older, "hosts": [
                    {"name": "atlas", "self": False, "cpu": 10, "mem": 20,
                     "gpus": [{"i": 0, "busy": True, "util": 30, "used": 4.0, "total": 48.0, "users": []}]}]}
                world.view = lambda carried=carried: {**base(), "resources": carried, "observed_at": readme_demo.NOW - 170}
                drawn[older] = readme_panel.projection(world, "claude", readme_panel.API, columns=44, rows=46, side=True)["panel"]
        self.assertEqual(["".join(p["text"] for p in row["host"]) for row in drawn[150]["resources"]], ["atlas"])
        self.assertTrue(drawn[150]["resources_summary"])
        self.assertEqual(drawn[session_panel.RESOURCES_MAX_AGE + 1]["resources"], [])

    def test_a_pass_that_cannot_read_the_sessions_whole_keeps_the_last_resources(self):
        """(남은 것 ④) A producer pass whose collection was not whole (``all_new`` false) used to publish no ``resources``, and the
        section dropped out for that pass: it now carries the last view on, as it was."""
        import human_wait_state as state
        import tools.fleet.collectors as collectors
        from tools.fleet.collectors import compute_hosts
        from tools.fleet.tests import readme_demo
        snapshot, _hosts = readme_demo.snapshot(NOW)
        clock = [NOW]
        quick = type("Now", (), {"__init__": lambda self, target, **_k: setattr(self, "t", target), "start": lambda self: self.t(),
                                 "is_alive": lambda self: False})
        with mock.patch.object(state, "_resources", {"started": 0.0, "at": 0.0, "snapshot": None, "thread": None, "on": True, "view": None}), \
                mock.patch("time.time", lambda: clock[0]), mock.patch.object(state.threading, "Thread", quick), \
                mock.patch.object(collectors, "collect_all", lambda **_k: snapshot), \
                mock.patch.object(compute_hosts, "collect", lambda **_k: sample()), \
                mock.patch.object(state, "_request_producer", lambda *a, **k: None):
            root = state.state_root()
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            published = []
            for whole in (True, False, False):
                snapshot.observations = {**snapshot.observations, "basic": {"all_new": whole}}
                (root / ".demand").write_text(json.dumps({"claude\0readme-claude-api": clock[0]}))
                os.chmod(root / ".demand", 0o600)
                state.note_resources_wanted(clock[0])
                self.assertTrue(state._refresh_cache())
                published.append((state._read_cache(now=clock[0], max_age=float("inf")) or {}).get("resources"))
                clock[0] += 30
        self.assertTrue(published[0] and published[0]["hosts"])
        self.assertEqual(published[1], published[0])
        self.assertEqual(published[2], published[0])


if __name__ == "__main__":
    unittest.main()
