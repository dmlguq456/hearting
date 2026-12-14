#!/usr/bin/env python3
"""`mem browse`: offline metadata page; bodies never embedded, store untouched."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

MEM = Path(__file__).resolve().parents[1] / "mem.py"
COLUMNS = ("id, tier, scope, type, status, delivery_state, cwd_origin, headline, body,"
           " created, updated, strength, last_accessed, expires, source, canonical_id,"
           " superseded_by, injection_flag, capsule_version, tags, links, entities,"
           " topics, artifact_refs, aliases")


def row(rid, tier, scope, rtype, status, headline, body, **kw):
    values = {"id": rid, "tier": tier, "scope": scope, "type": rtype, "status": status,
              "delivery_state": "ordinary", "cwd_origin": kw.get("cwd_origin", "git:example/repo"),
              "headline": headline, "body": body, "created": "2026-01-01", "updated": "2026-01-02",
              "strength": 3, "last_accessed": "2026-01-03", "expires": None, "source": "fixture",
              "canonical_id": rid, "superseded_by": None, "injection_flag": 0, "capsule_version": 1,
              "tags": '["fixture"]', "links": "[]", "entities": '["someone"]', "topics": "[]",
              "artifact_refs": "[]", "aliases": "[]"}
    values.update(kw)
    names = [c.strip() for c in COLUMNS.split(",")]
    return tuple(values.get(name) for name in names)


class BrowsePageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mem-browse-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.store = self.root / "store"
        self.store.mkdir()
        self.state = self.root / "state"
        self.db = self.store / "memory.db"
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE records(id TEXT, tier TEXT, scope TEXT, type TEXT, status TEXT,"
                    " delivery_state TEXT, cwd_origin TEXT, headline TEXT, body TEXT, created TEXT,"
                    " updated TEXT, strength INTEGER, last_accessed TEXT, expires TEXT, source TEXT,"
                    " canonical_id TEXT, superseded_by TEXT, injection_flag INTEGER,"
                    " capsule_version INTEGER, tags TEXT, links TEXT, entities TEXT, topics TEXT,"
                    " artifact_refs TEXT, aliases TEXT)")
        con.executemany(f"INSERT INTO records VALUES({','.join('?' * 25)})", [
            row("rec-active", "durable", "project", "lesson", "active", "Active lesson headline", "SECRET-BODY-ACTIVE"),
            row("rec-super", "working", "project", "task", "superseded", "Superseded task headline", "SECRET-BODY-SUPERSEDED"),
            row("rec-global", "durable", "global", "preference", "active", "Global preference headline", "SECRET-BODY-GLOBAL",
                cwd_origin="global"),
        ])
        con.commit()
        con.close()
        (self.store / "deleted-records.jsonl").write_text(json.dumps(
            {"id": "rec-gone", "tier": "working", "scope": "project", "type": "note", "status": "active",
             "delivery_state": "ordinary", "cwd_origin": "git:example/repo", "headline": "Graveyard headline",
             "body": "SECRET-BODY-GRAVEYARD", "_deleted_at": "2026-02-01", "_action": "delete"}) + "\n",
            encoding="utf-8")
        self.env = self._environment()

    def _environment(self, **extra):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_", "FLEET_"))}
        env.pop("PYTHONPYCACHEPREFIX", None)
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        env.update({"HOME": str(self.home), "XDG_STATE_HOME": str(self.state),
                    "MEM_STORE": str(self.store), "MEM_EXCHANGE_AUTO": "0", "TMPDIR": "/tmp"})
        env.update(extra)
        return env

    def run_browse(self, *args):
        return subprocess.run([sys.executable, str(MEM), "browse", *args], cwd=self.root, env=self.env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

    def payload(self, out):
        page = out.read_text(encoding="utf-8")
        raw = re.search(r'<script type="application/json" id="data">(.*?)</script>', page, re.S).group(1)
        return page, json.loads(raw.replace("<\\/", "</"))

    def test_page_embeds_metadata_only_with_counts_matching_the_store(self):
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        out = self.root / "elsewhere" / "browse.html"
        result = self.run_browse("--out", str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(out.read_bytes() and stat.S_IMODE(out.stat().st_mode), 0o600)
        page, data = self.payload(out)
        for secret in ("SECRET-BODY-ACTIVE", "SECRET-BODY-SUPERSEDED", "SECRET-BODY-GLOBAL", "SECRET-BODY-GRAVEYARD"):
            self.assertNotIn(secret, page)
        rows = data["rows"]
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        for tier, scope, n in con.execute("SELECT tier, scope, COUNT(*) FROM records GROUP BY tier, scope"):
            self.assertEqual(sum(1 for r in rows if r["tier"] == tier and r["scope"] == scope and r["source"] == "db"), n)
        con.close()
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id["rec-super"]["status"], "superseded")  # embedded, hidden by default in the page JS
        self.assertIn('r.status !== "superseded"', page)
        self.assertEqual(by_id["rec-gone"]["source"], "graveyard")
        self.assertEqual(by_id["rec-active"]["entities"], ["someone"])
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)

    def test_default_output_lands_in_the_state_folder_at_0600(self):
        result = self.run_browse()
        self.assertEqual(result.returncode, 0, result.stderr)
        out = self.state / "agent-memory" / "browse.html"
        self.assertTrue(out.exists(), result.stdout)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)


class BrowseGraphTest(unittest.TestCase):
    """The connection view: strong edges, defaults, cap, cycles, escaping."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mem-browse-graph-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"; self.home.mkdir()
        self.store = self.root / "store"; self.store.mkdir()
        self.state = self.root / "state"
        self.db = self.store / "memory.db"
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE records(id TEXT, tier TEXT, scope TEXT, type TEXT, status TEXT,"
                    " delivery_state TEXT, cwd_origin TEXT, headline TEXT, body TEXT, created TEXT,"
                    " updated TEXT, strength INTEGER, last_accessed TEXT, expires TEXT, source TEXT,"
                    " canonical_id TEXT, superseded_by TEXT, injection_flag INTEGER,"
                    " capsule_version INTEGER, tags TEXT, links TEXT, entities TEXT, topics TEXT,"
                    " artifact_refs TEXT, aliases TEXT)")
        rows = [
            row("g-root", "durable", "project", "decision", "active", "Root decision", "SECRET-ROOT"),
            row("g-child1", "working", "project", "task", "superseded", "Child one", "SECRET-C1",
                canonical_id="g-root", superseded_by="g-root"),
            row("g-child2", "working", "project", "task", "superseded", "Child two", "SECRET-C2",
                canonical_id="g-root", superseded_by="g-root", links='["g-child1"]'),
            row("g-a", "durable", "project", "lesson", "active", "Alpha lesson", "SECRET-A",
                links='["g-b"]', topics='["t1"]'),
            row("g-b", "durable", "project", "lesson", "active",
                'Evil </script><b>& "q" headline', "SECRET-B",
                links='["g-a","g-b","g-missing"]', topics='["t1"]'),
            row("g-orphan", "durable", "project", "note", "active", "Orphan note", "SECRET-O",
                topics='["t1"]'),
            row("g-ghost", "durable", "project", "note", "active", "Ghost ref", "SECRET-G",
                canonical_id="g-missing-root"),
        ]
        rows += [row(f"g-many-{i:02d}", "working", "project", "task", "superseded",
                     f"Many child {i}", f"SECRET-M{i}",
                     canonical_id="g-root", superseded_by="g-root") for i in range(35)]
        rows.append(row("g-survivor", "durable", "project", "decision", "active",
                        "Merge survivor", "SECRET-SURVIVOR"))
        rows.append(row("g2-root", "durable", "project", "decision", "active",
                        "Ring2 root", "SECRET-G2ROOT"))
        for i in range(12):
            links = '["g2-c00","g2-c01"]' if i == 0 else ('["g2-c02","g2-c03"]' if i == 1 else "[]")
            rows.append(row(f"g2-p{i:02d}", "working", "project", "task", "superseded",
                            f"Parent {i}", f"SECRET-P{i}",
                            canonical_id="g2-root", superseded_by="g2-root", links=links))
        for i in range(4):
            rows.append(row(f"g2-c{i:02d}", "durable", "project", "note", "active",
                            f"Child {i}", f"SECRET-G2C{i}"))
        # Both rings can fit more nodes together than the whole view allows.
        rows.append(row("dense", "durable", "project", "note", "active", "Dense", ""))
        for i in range(16):
            parent = f"dense-p{i}"
            rows.append(row(parent, "durable", "project", "note", "active",
                            "Parent", "", canonical_id="dense"))
            for j in range(2):
                rows.append(row(f"{parent}-c{j}", "durable", "project", "note", "active",
                                "Child", "", canonical_id=parent))
        con.executemany(f"INSERT INTO records VALUES({','.join('?' * 25)})", rows)
        con.commit(); con.close()
        def grave(rid, headline, canonical_id, survivor):
            return {"id": rid, "tier": "working", "scope": "project", "type": "task",
                    "status": "active", "delivery_state": "ordinary",
                    "cwd_origin": "git:example/repo", "headline": headline,
                    "body": "SECRET-MERGED-" + rid, "created": "2026-01-01",
                    "updated": "2026-01-02", "strength": 1, "last_accessed": None,
                    "expires": None, "source": "fixture", "canonical_id": canonical_id,
                    "superseded_by": None, "injection_flag": 0, "capsule_version": 1,
                    "tags": [], "links": [], "entities": [], "topics": [],
                    "artifact_refs": [], "aliases": [],
                    "_deleted_at": "2026-02-01", "_action": "merge", "_canonical": survivor}
        (self.store / "deleted-records.jsonl").write_text(
            "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in [
                grave("g-merged-old", "Merged old record", "g-merged-old", "g-survivor"),
                grave("g-merged-dup", "Merged dup record", "g-survivor", "g-survivor"),
                grave("g-merged-gone", "Merged gone record", "g-merged-gone", "g-no-such"),
            ]), encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_", "FLEET_"))}
        self.env.pop("PYTHONPYCACHEPREFIX", None)
        self.env.update({"HOME": str(self.home), "XDG_STATE_HOME": str(self.state),
                         "MEM_STORE": str(self.store), "MEM_EXCHANGE_AUTO": "0", "TMPDIR": "/tmp"})

    def browse_page(self):
        out = self.root / "browse.html"
        result = subprocess.run([sys.executable, str(MEM), "browse", "--out", str(out)],
                                cwd=self.root, env=self.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        page = out.read_text(encoding="utf-8")
        raw = re.search(r'<script type="application/json" id="data">(.*?)</script>', page, re.S).group(1)
        return page, json.loads(raw.replace("<\\/", "</"))

    def test_graph_edges_direction_dedupe_missing_and_cycle(self):
        page, data = self.browse_page()
        edges = {(e["a"], e["b"], e["t"]) for e in data["graph"]["edges"]}
        # canonical + superseded_by naming the same successor dedupe to one canon edge
        self.assertEqual(sum(1 for e in edges if e == ("g-root", "g-child1", "canon")), 1)
        self.assertIn(("g-root", "g-child2", "canon"), edges)
        self.assertIn(("g-child2", "g-child1", "link"), edges)
        # cycle stored both ways; self-link and dangling link target excluded
        self.assertIn(("g-a", "g-b", "link"), edges)
        self.assertIn(("g-b", "g-a", "link"), edges)
        self.assertNotIn(("g-b", "g-b", "link"), edges)
        self.assertNotIn(("g-b", "g-missing", "link"), edges)
        self.assertEqual(data["graph"]["missing"], {"canonical": 2, "superseded_by": 0})
        # real merge: graveyard _action=merge + _canonical becomes a canon edge
        self.assertEqual(sum(1 for e in edges if e == ("g-survivor", "g-merged-old", "canon")), 1)
        self.assertEqual(sum(1 for e in edges if e == ("g-survivor", "g-merged-dup", "canon")), 1)
        for secret in ("SECRET-ROOT", "SECRET-C1", "SECRET-A", "SECRET-B", "SECRET-M0"):
            self.assertNotIn(secret, page)
        # special characters in a headline cannot break out of the data script
        self.assertEqual(page.count("</script>"), 2)
        by_id = {r["id"]: r for r in data["rows"]}
        self.assertIn("</script>", by_id["g-b"]["headline"])
        # defaults chosen by the user: same-topic dashed off, depth 2
        self.assertIn("let gShowWeak = false;", page)
        self.assertIn("let gMaxDepth = 2;", page)
        self.assertIn("연결 따라가기", page)
        self.assertIn("약한 간선 보이기", page)
        self.assertIn("따라갈 단계", page)
        # exact legend sentence for the canon edge
        self.assertIn("대체·합침 — 정본으로 가는 간선, 화살표는 대체된 옛 기록을 가리킵니다", page)
        # list + filters + back-to-list control survive
        self.assertIn('id="show-superseded"', page)
        self.assertIn("\uBAA9\uB85D\uC73C\uB85C", page)  # back-to-list label in the page JS
        self.assertIn("scrollIntoView", page)

    @unittest.skipUnless(shutil.which("node"), "node logs layout geometry")
    def test_graph_layout_defaults_depth_weak_cap_and_cycles(self):
        page, _data = self.browse_page()
        block = re.search(r"/\* graph-block-start \*/([\s\S]*?)/\* graph-block-end \*/", page).group(1)
        harness = r"""
const fs = require("fs");
const page = fs.readFileSync(process.argv[2], "utf8");
const DATA = JSON.parse(page.match(/id="data">(.*?)<\/script>/s)[1]);
""" + block + r"""
const vb = page.match(/gel\("svg", \{viewBox: "0 0 (\d+) (\d+)"/);
const W = +vb[1], H = +vb[2];
const bw = page.match(/const w = id === centerId \? (\d+) : (\d+), h = id === centerId \? (\d+) : (\d+)/).slice(1).map(Number);
function check(center) {
  const pos = graphLayout(center, GN, GADJ);
  const a = [...pos.entries()]; let ov = 0, clip = 0;
  for (const [id, p] of a) {
    const w = id === center ? bw[0] : bw[1], h = id === center ? bw[2] : bw[3];
    if (p.x - w / 2 < 0 || p.x + w / 2 > W || p.y - h / 2 < 0 || p.y + h / 2 > H) clip++;
  }
  for (let i = 0; i < a.length; i++) for (let j = i + 1; j < a.length; j++) {
    const [ia, pa] = a[i], [ib, pb] = a[j];
    const wa = ia === center ? bw[0] : bw[1], wb = ib === center ? bw[0] : bw[1];
    const ha = ia === center ? bw[2] : bw[3], hb = ib === center ? bw[2] : bw[3];
    if (Math.abs(pa.x - pb.x) < (wa + wb) / 2 && Math.abs(pa.y - pb.y) < (ha + hb) / 2) ov++;
  }
  return {shown: pos.size, ov, clip, rings: [...pos.values()].map(p => p.ring), ids: [...pos.keys()]};
}
const out = {};
out.rootDefault = check("g-root");
out.orphanDefault = check("g-orphan");
gShowWeak = true; out.orphanWeak = check("g-orphan"); gShowWeak = false;
gMaxDepth = 1; out.rootDepth1 = check("g-root"); gMaxDepth = 2;
out.cycleA = check("g-a");
out.reachableRoot = graphReachable("g-root", GADJ);
out.g2root = check("g2-root");
out.dense = check("dense");
gShowWeak = true;
out.denseWeak = check("dense");
out.rootWeak = check("g-root");
gShowWeak = false;
let worstOv = 0, worstClip = 0, worstId = null;
for (const id of GN.keys()) {
  const r = check(id);
  if (r.ov > worstOv || r.clip > worstClip) { worstOv = r.ov; worstClip = r.clip; worstId = id; }
}
out.worst = {id: worstId, ov: worstOv, clip: worstClip};
const ep = edgePoint({x: 0, y: 0}, {x: 300, y: 80}, 120, 32);
out.edgePoint = {x: ep.x, y: ep.y};
console.log(JSON.stringify(out));
"""
        script = self.root / "harness.js"
        page_path = self.root / "browse.html"
        script.write_text(harness, encoding="utf-8")
        result = subprocess.run(["node", str(script), str(page_path)], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        root = out["rootDefault"]
        self.assertLessEqual(root["shown"], 30)
        self.assertEqual((root["ov"], root["clip"]), (0, 0))
        self.assertEqual(out["reachableRoot"], 37)  # 35 many + child1 + child2, over the cap
        self.assertEqual(out["orphanDefault"]["shown"], 1)  # weak off by default: isolated
        self.assertGreater(out["orphanWeak"]["shown"], 1)
        self.assertIn("g-a", out["orphanWeak"]["ids"])
        self.assertTrue(all(r <= 1 for r in out["rootDepth1"]["rings"]))
        self.assertIn("g-b", out["cycleA"]["ids"])
        self.assertEqual((out["cycleA"]["ov"], out["cycleA"]["clip"]), (0, 0))
        self.assertEqual((out["worst"]["ov"], out["worst"]["clip"]), (0, 0), out["worst"])
        self.assertEqual((out["g2root"]["ov"], out["g2root"]["clip"]), (0, 0))
        self.assertLessEqual(out["g2root"]["shown"], 30)
        self.assertIn("g2-c00", out["g2root"]["ids"])
        for view in (out["dense"], out["denseWeak"]):
            self.assertEqual(view["shown"], 30)
            self.assertEqual(view["rings"].count(1), 16)
            self.assertEqual(view["rings"].count(2), 13)
            self.assertEqual((view["ov"], view["clip"]), (0, 0))
        self.assertEqual((out["rootWeak"]["ov"], out["rootWeak"]["clip"]), (0, 0))
        ep = out["edgePoint"]
        self.assertTrue(abs(abs(ep["x"] - 300) - 120) < 0.01 or abs(abs(ep["y"] - 80) - 32) < 0.01, ep)

    @unittest.skipUnless(shutil.which("node"), "node syntax-checks the generated page script")
    def test_generated_page_script_is_valid_javascript(self):
        # Regression: JS "\n" escapes inside the (non-raw) page template must
        # reach the generated HTML as backslash-n, not literal newlines, or
        # the whole page script fails to parse in the browser.
        page, _data = self.browse_page()
        script = re.search(r"<script>\n(.*?)</script>", page, re.S).group(1)
        js = self.root / "page-script.js"
        js.write_text(script, encoding="utf-8")
        result = subprocess.run(["node", "--check", str(js)], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
