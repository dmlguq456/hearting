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
            # Exercise topic matching in isolation. The fixture's shared default
            # entity would otherwise fill the entire ring with unrelated records.
            row("g-orphan", "durable", "project", "note", "active", "Orphan note", "SECRET-O",
                topics='["t1"]', entities="[]"),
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
        self.assertCountEqual(out["orphanWeak"]["ids"], ["g-orphan", "g-a", "g-b"])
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

    @unittest.skipUnless(shutil.which("node"), "node runs the document exporter")
    def test_mermaid_follows_placed_rows_and_direct_relations(self):
        page, data = self.browse_page()
        self.assertIn("문서에 붙일 Mermaid 텍스트", page)
        block = re.search(r"/\* graph-block-start \*/([\s\S]*?)/\* graph-block-end \*/", page).group(1)
        harness = r"""
const assert = require("node:assert/strict");
const DATA = JSON.parse(require("fs").readFileSync(0, "utf8"));
""" + block + r"""
function diagram(center, weak = false, depth = 2, reverse = false) {
  gShowWeak = weak;
  gMaxDepth = depth;
  const nodes = reverse ? new Map([...GN].reverse()) : GN;
  const adj = reverse ? buildGraphAdj(DATA.rows, [...DATA.graph.edges].reverse()) : GADJ;
  const pos = graphLayout(center, nodes, adj);
  const text = graphMermaid(pos, nodes);
  const [header, ...lines] = text.split("\n");
  assert.equal(header, "graph TD");
  assert.doesNotMatch(text, /g-root|g-child|g-merged|g-missing|g-no-such|SECRET/);
  const names = new Map(), edges = [];
  for (const line of lines) {
    const node = line.trim().match(/^(n\d+)\["([^"]*)"\]$/);
    if (node) {
      assert.ok(!names.has(node[1]));
      names.set(node[1], node[2].replace(/#(\d+);/g, (_, code) => String.fromCodePoint(+code)));
    } else {
      const [, a, label, b] = line.trim().match(/^(n\d+) -->\|([^|]+)\| (n\d+)$/);
      assert.ok(names.has(a) && names.has(b) && a !== b);
      edges.push([names.get(a), label, names.get(b)]);
    }
  }
  assert.equal(names.size, pos.size);
  assert.ok(names.size <= 30);
  return {text, titles:[...names.values()].sort(), edges};
}
const old = diagram("g-child1", false, 1);
assert.deepEqual(old.titles, ["Child one", "Child two", "Root decision"]);
assert.deepEqual(old.edges, [
  ["Child one", "대체", "Root decision"],
  ["Child two", "대체", "Root decision"],
  ["Child two", "링크", "Child one"]
]);
assert.deepEqual(diagram("g-survivor").edges, [
  ["Merged dup record", "합침", "Merge survivor"],
  ["Merged old record", "합침", "Merge survivor"]
]);
assert.deepEqual(diagram("g-ghost").edges, []);
const weak = diagram("g-orphan", true);
assert.deepEqual(diagram("g-orphan").titles, ["Orphan note"]);
const evil = 'Evil </script><b>& "q" headline';
assert.deepEqual(weak.edges, [["Alpha lesson", "링크", evil], [evil, "링크", "Alpha lesson"]]);
assert.equal(weak.titles.length, 3);
const dense = diagram("dense");
assert.equal(dense.titles.length, 30);
assert.equal(dense.edges.filter(([a, k, b]) => a === "Parent" && k === "정본" && b === "Dense").length, 16);
assert.equal(dense.titles.filter(t => t === "Child").length, 13);
assert.equal(diagram("dense", false, 1).titles.length, 17);
for (const id of ["g-root", "dense", "g-ghost"]) {
  for (const weak of [false, true])
    assert.equal(diagram(id, weak).text, diagram(id, weak, 2, true).text);
}
"""
        result = subprocess.run(["node", "-e", harness], text=True, capture_output=True,
                                input=json.dumps(data), timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "node runs the document exporter")
    def test_mermaid_preserves_distinct_relations_and_literal_titles(self):
        page, _ = self.browse_page()
        block = re.search(r"/\* graph-block-start \*/([\s\S]*?)/\* graph-block-end \*/", page).group(1)
        harness = r"""
const DATA = {rows: [
  {id:"z", headline:"same"},
  {id:"b", headline:"same"},
  {id:"c", headline:""},
  {id:"a", headline:'Multi\nline "q" --> tail #1; &quot; `x`', canonical_id:"b",
    superseded_by:"z", links:["z", "z", "outside", "a"]},
  {id:"outside", headline:"Offscreen"},
], graph:{edges:[]}};
""" + block + r"""
const pos = new Map(["a", "b", "c", "z"].map(id => [id, {}]));
console.log(graphMermaid(pos, GN));
"""
        result = subprocess.run(["node", "-e", harness], text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "graph TD",
            '    n1["Multi line #34;q#34; --#62; tail #35;1; #38;quot; #96;x#96;"]',
            '    n2["same"]', '    n3["제목 없음"]', '    n4["same"]',
            "    n1 -->|대체| n4", "    n1 -->|정본| n2", "    n1 -->|링크| n4",
        ])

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


class BrowseCoocTest(unittest.TestCase):
    """Co-occurrence view aggregates mirror the `mem topics` population."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mem-browse-cooc-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"; self.home.mkdir()
        self.store = self.root / "store"; self.store.mkdir()
        self.state = self.root / "state"
        self.db = self.store / "memory.db"
        self.pkey = re.sub(r"[/._]", "-", str(self.root))  # enc_cwd, non-git fixture root
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE records(id TEXT PRIMARY KEY, tier TEXT, scope TEXT, type TEXT, status TEXT,"
                    " delivery_state TEXT, cwd_origin TEXT, headline TEXT, body TEXT, created TEXT,"
                    " updated TEXT, strength INTEGER, last_accessed TEXT, expires TEXT, source TEXT,"
                    " canonical_id TEXT, superseded_by TEXT, injection_flag INTEGER,"
                    " capsule_version INTEGER, tags TEXT, links TEXT, entities TEXT, topics TEXT,"
                    " artifact_refs TEXT, aliases TEXT)")
        con.execute("CREATE TABLE record_topics(record_id TEXT REFERENCES records(id), topic TEXT)")
        rows = [
            row("g1", "durable", "global", "note", "active", "Headline g1", "SECRET-G1",
                cwd_origin="global", topics='["speech","speech"]', entities='["E1","E1","E2"]'),
            row("g2", "durable", "global", "note", "active", "Headline g2", "SECRET-G2",
                cwd_origin="global", topics='["speech"]', entities='["E1"]'),
            row("p-other", "durable", "project", "note", "active", "Other project", "SECRET-PO",
                cwd_origin="git:other/repo", topics='["speech"]', entities='["E1"]'),
            row("p-here", "durable", "project", "note", "active", "Here project", "SECRET-PH",
                cwd_origin=self.pkey, topics='["vision"]', entities='[]'),
            row("sup", "durable", "global", "note", "superseded", "Superseded", "SECRET-SUP",
                cwd_origin="global", topics='["speech"]', entities='["E1"]'),
            row("flag", "durable", "global", "note", "active", "Flagged", "SECRET-FLAG",
                cwd_origin="global", topics='["speech"]', entities='["E9"]', injection_flag=1),
            row("old", "durable", "global", "note", "active", "Expired", "SECRET-OLD",
                cwd_origin="global", topics='["speech"]', entities='[]', expires="2000-01-01"),
        ]
        rows += [row(f"gt{i:02d}", "durable", "global", "note", "active", f"Topic row {i}",
                     f"SECRET-T{i}", cwd_origin="global", topics=f'["t{i:02d}"]', entities='[]')
                 for i in range(35)]
        con.executemany(f"INSERT INTO records VALUES({','.join('?' * 25)})", rows)
        for rid, tops in [("g1", ["speech"]), ("g2", ["speech"]), ("p-other", ["speech"]),
                          ("p-here", ["vision"]), ("sup", ["speech"]), ("flag", ["speech"]),
                          ("old", ["speech"])] + [(f"gt{i:02d}", [f"t{i:02d}"]) for i in range(35)]:
            for tp in tops:
                con.execute("INSERT INTO record_topics VALUES(?,?)", (rid, tp))
        con.commit(); con.close()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_", "FLEET_"))}
        self.env.pop("PYTHONPYCACHEPREFIX", None)
        self.env.update({"HOME": str(self.home), "XDG_STATE_HOME": str(self.state),
                         "MEM_STORE": str(self.store), "MEM_EXCHANGE_AUTO": "0", "TMPDIR": "/tmp"})

    def run_mem(self, *args):
        return subprocess.run([sys.executable, str(MEM), *args], cwd=self.root, env=self.env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)

    def browse_page(self):
        out = self.root / "browse.html"
        result = self.run_mem("browse", "--out", str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        page = out.read_text(encoding="utf-8")
        raw = re.search(r'<script type="application/json" id="data">(.*?)</script>', page, re.S).group(1)
        return page, json.loads(raw.replace("<\\/", "</"))

    def test_cooc_matches_topics_population_counts_and_ids(self):
        page, data = self.browse_page()
        cooc = data["cooc"]
        # mem topics CLI is the oracle for the same population and counts
        cli = self.run_mem("topics")
        self.assertEqual(cli.returncode, 0, cli.stderr)
        cli_counts = {}
        for line in cli.stdout.splitlines():
            m = re.match(r"\s{2}(.+): (\d+)\s*$", line)
            if m:
                cli_counts[m.group(1)] = int(m.group(2))
        self.assertEqual({t["name"]: t["count"] for t in cooc["topics"]},
                         cli_counts)
        self.assertEqual(cooc["topics"][0]["name"], "speech")
        self.assertEqual(cooc["topics"][0]["count"], 4)  # g1,g2,flag,old; other-project and superseded out
        self.assertEqual(cooc["total"], 5 + 35)  # population includes the 35 topic rows
        self.assertEqual(cooc["withTopic"], 5 + 35)
        self.assertNotIn("SECRET-G1", page)
        # per-topic records match `mem topics speech`; entity duplicates count once
        cli_topic = self.run_mem("topics", "speech")
        cli_ids = {ln.split("] ", 1)[1].split(":", 1)[0] for ln in cli_topic.stdout.splitlines()
                   if ln.startswith("  [")}
        self.assertEqual(set(cooc["byTopic"]["speech"]["records"]), cli_ids)
        self.assertEqual(dict(cooc["byTopic"]["speech"]["entities"]).get("E1"), 2)
        # top-30 boundary: t30..t34 fall off the list
        names = [t["name"] for t in cooc["topics"]]
        self.assertEqual(len(names), 30)
        self.assertIn("t00", names); self.assertNotIn("t30", names)
        self.assertEqual(cooc["byTopic"]["t00"]["entities"], [])  # topic with records but no entities
        self.assertIn("지시문 삽입이 의심돼 자동 회상에서 제외된 활성 기록도 포함됩니다", page)  # expired/flagged inclusion disclosed
        self.assertIn("100 * tp.count / COOC.total", page)  # topic bars: denominator = whole population
        self.assertIn("100 * n / info.total", page)  # entity bars: denominator = selected topic records
        for needle in ("주제별로 함께 나온 개체 보기", "현재 프로젝트와 전역에서 표시 가능한 활성 기록",
                       "주제별 기록 수", "연결 따라가기", 'id="cooc-back"', 'id="list-view"'):
            self.assertIn(needle, page)

    def test_cooc_index_table_is_exclusive_when_present(self):
        # A record whose topics exist only in JSON (no record_topics row) is
        # not counted while the index table exists: no per-row JSON mixing.
        # (The read-write CLI backfills the index on open, so this state is
        # only reachable in a read-only browse of a not-yet-migrated store.)
        con = sqlite3.connect(self.db)
        con.execute(
            "INSERT INTO records VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            row("jsononly", "durable", "global", "note", "active", "Json only", "SECRET-JO",
                cwd_origin="global", topics='["jsononly"]', entities='["E1"]'))
        con.commit(); con.close()
        _page, data = self.browse_page()
        self.assertNotIn("jsononly", {t["name"] for t in data["cooc"]["topics"]})
        self.assertEqual(data["cooc"]["total"], 6 + 35)  # row counts in population, topic does not

    def test_cooc_uses_normalized_legacy_topics_only_without_an_index(self):
        con = sqlite3.connect(self.db)
        con.execute("DROP TABLE record_topics")
        con.execute("UPDATE records SET topics=? WHERE id='g1'",
                    (json.dumps([" Speech ", "SPEECH", "", 42]),))
        con.commit()
        con.close()
        page, data = self.browse_page()
        self.assertFalse(data["cooc"]["indexed"])
        self.assertIn("주제 색인이 없어", page)
        self.assertEqual(data["cooc"]["topics"][0], {"name": "speech", "count": 4})

    def test_cooc_unreadable_membership_does_not_guess_or_erase_the_list(self):
        con = sqlite3.connect(self.db)
        con.execute("ALTER TABLE record_topics RENAME COLUMN topic TO invalid")
        con.commit()
        con.close()
        page, data = self.browse_page()
        self.assertIsNone(data["cooc"])
        self.assertIn("주제 정보를 확인할 수 없습니다", page)
        self.assertIn("g1", [r["id"] for r in data["rows"]])

    def test_cooc_unreadable_conflicts_do_not_relax_visibility(self):
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE sync_conflicts(unexpected TEXT)")
        con.commit()
        con.close()
        _, data = self.browse_page()
        self.assertIsNone(data["cooc"])
        self.assertTrue(data["rows"])

    def test_cooc_rows_and_topics_use_one_snapshot(self):
        # A second writer commits between the metadata scan and the topic query.
        con = sqlite3.connect(self.db)
        self.assertEqual(con.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        con.close()
        code = """
import runpy, sqlite3, sys
browse = runpy.run_path(sys.argv[1])["browse"]
env = browse.__globals__
original = env["_browse_cooc"]
def interleave(reader, rows):
    writer = sqlite3.connect(env["DB"])
    with writer:
        writer.execute("UPDATE records SET entities=? WHERE id='g2'", ('["changed"]',))
        writer.execute("UPDATE record_topics SET topic='changed' WHERE record_id='g2'")
    writer.close()
    return original(reader, rows)
env["_browse_cooc"] = interleave
browse(sys.argv[2])
"""
        out = self.root / "snapshot.html"
        result = subprocess.run([sys.executable, "-c", code, str(MEM), str(out)],
                                cwd=self.root, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        raw = re.search(r'<script type="application/json" id="data">(.*?)</script>',
                        out.read_text(encoding="utf-8"), re.S).group(1)
        before = json.loads(raw)["cooc"]["byTopic"]
        self.assertIn("g2", before["speech"]["records"])
        self.assertEqual(dict(before["speech"]["entities"])["E1"], 2)
        self.assertNotIn("changed", before)
        _, after = self.browse_page()
        self.assertEqual(after["cooc"]["byTopic"]["changed"]["entities"], [["changed", 1]])

    @unittest.skipUnless(shutil.which("node"), "node checks the graph record lookup")
    def test_cooc_and_graph_prefer_live_then_last_archived_copy(self):
        history = [
            {"id": "g2", "headline": "Old title", "entities": ["obsolete"], "_action": "prune"},
            {"id": "former", "headline": "First deletion", "_action": "prune"},
            {"id": "former", "headline": "Merged later", "_action": "merge", "_canonical": "g2"},
        ]
        (self.store / "deleted-records.jsonl").write_text(
            "".join(json.dumps(item) + "\n" for item in history), encoding="utf-8")
        page, data = self.browse_page()
        self.assertIn("g2", data["cooc"]["byTopic"]["speech"]["records"])
        block = re.search(r"/\* graph-block-start \*/([\s\S]*?)/\* graph-block-end \*/", page).group(1)
        script = ('const DATA = JSON.parse(require("fs").readFileSync(0,"utf8"));\n' +
                  block + '\nconsole.log(JSON.stringify([GN.get("g2"), GN.get("former")]))')
        result = subprocess.run(["node", "-e", script], input=json.dumps(data), text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        record, archived = json.loads(result.stdout)
        self.assertEqual((record["source"], record["headline"], record["entities"]),
                         ("db", "Headline g2", ["E1"]))
        self.assertEqual((archived["headline"], archived["_action"], archived["_canonical"]),
                         ("Merged later", "merge", "g2"))

    def test_cooc_recall_differs_on_flagged_and_expired(self):
        _page, data = self.browse_page()
        cooc_ids = set(data["cooc"]["byTopic"]["speech"]["records"])
        self.assertIn("flag", cooc_ids)   # mem topics population includes flagged rows
        self.assertIn("old", cooc_ids)    # ...and expired-but-active rows
        rebuild = self.run_mem("index", "--rebuild")  # direct-inserted fixture rows need capsules
        self.assertEqual(rebuild.returncode, 0, rebuild.stderr)
        recall = self.run_mem("recall", "speech", "--topic", "speech", "--json", "--no-touch")
        self.assertEqual(recall.returncode, 0, recall.stderr)
        recall_ids = {r["id"] for r in json.loads(recall.stdout)["results"]}
        self.assertNotIn("flag", recall_ids)  # recall excludes injection-flagged
        self.assertNotIn("old", recall_ids)   # recall excludes expired
        self.assertTrue({"g1", "g2"} <= recall_ids)

    def test_cooc_old_schema_db_still_opens_the_list(self):
        db = self.store / "old.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE records(id TEXT, tier TEXT, scope TEXT, type TEXT, status TEXT,"
                    " headline TEXT, created TEXT, updated TEXT, cwd_origin TEXT)")
        con.execute("INSERT INTO records VALUES('old1','durable','global','note','active','Old headline','2026-01-01','2026-01-02','global')")
        con.commit(); con.close()
        out = self.root / "old-browse.html"
        # point MEM_STORE at a store whose memory.db is the old-schema file
        (self.store / "memory.db").rename(self.store / "memory-modern.db")
        db.rename(self.store / "memory.db")
        try:
            result = self.run_mem("browse", "--out", str(out))
            self.assertEqual(result.returncode, 0, result.stderr)
            page = out.read_text(encoding="utf-8")
            self.assertIn('id="rows"', page)
            self.assertIn("주제별로 함께 나온 개체 보기", page)
        finally:
            (self.store / "memory.db").rename(db)
            (self.store / "memory-modern.db").rename(self.store / "memory.db")


if __name__ == "__main__":
    unittest.main(verbosity=2)
