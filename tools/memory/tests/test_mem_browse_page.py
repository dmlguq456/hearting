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


if __name__ == "__main__":
    unittest.main(verbosity=2)
