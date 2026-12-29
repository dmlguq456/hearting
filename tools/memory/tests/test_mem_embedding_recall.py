#!/usr/bin/env python3
"""Embedding neighbors trail explicit recall only when MEM_EMBEDDING_RECALL=1.

Fake `onnxruntime`/`tokenizers` packages (bag-of-words hashing into 384 bins)
stand in for the real ONNX path, so the store, the golden output, the lazy
backfill and the failure fallbacks are all exercised against the real `mem`
CLI without downloading anything. The query/passage instruction tokens are
dropped by the fake tokenizer, as a trained model absorbs them.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
MEM = ROOT / "tools" / "memory" / "mem.py"
sys.path.insert(0, str(ROOT / "utilities"))
from harness_capabilities import session_env  # noqa: E402

SESSION = "sess-embed-1"
FAKE_TOKENIZERS = '''
import re, zlib
class _Encoding:
    def __init__(self, ids):
        self.ids = ids
class Tokenizer:
    def __init__(self, path=None):
        pass
    @classmethod
    def from_file(cls, path):
        return cls(path)
    def token_to_id(self, token):
        return 0
    def encode(self, text):
        ids = []
        for tok in re.findall(r"[0-9A-Za-z가-힣]+", text.lower()):
            if tok in ("query", "passage"):
                continue
            ids.append(1 + zlib.crc32(tok.encode()) % 30000)
        return _Encoding(ids or [1])
'''
FAKE_ONNXRUNTIME = '''
import os
class _Input:
    def __init__(self, name):
        self.name = name
class _Output:
    name = "last_hidden_state"
class InferenceSession:
    def __init__(self, path, providers=None):
        if os.environ.get("FAKE_ONNX_BROKEN"):
            raise RuntimeError("broken fixture runtime")
    def get_inputs(self):
        return [_Input("input_ids"), _Input("attention_mask"), _Input("token_type_ids")]
    def get_outputs(self):
        return [_Output()]
    def run(self, names, feed):
        out = []
        for row in feed["input_ids"]:
            seq = []
            for token in row:
                vec = [0.0] * 384
                vec[int(token) % 384] = 1.0
                seq.append(vec)
            out.append(seq)
        return [out]
'''


class EmbeddingRecallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mem-embed-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ("home", "project", "model"):
            (self.root / name).mkdir()
        (self.root / "model" / "model.onnx").write_bytes(b"fixture")
        (self.root / "model" / "tokenizer.json").write_text("{}")
        fakelibs = self.root / "fakelibs"
        (fakelibs / "tokenizers").mkdir(parents=True)
        (fakelibs / "onnxruntime").mkdir(parents=True)
        (fakelibs / "tokenizers" / "__init__.py").write_text(FAKE_TOKENIZERS)
        (fakelibs / "onnxruntime" / "__init__.py").write_text(FAKE_ONNXRUNTIME)
        self.fakelibs = fakelibs
        self.n = 0

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_", "CLAUDE", "FLEET_"))}
        env.pop("PYTHONPYCACHEPREFIX", None)
        env.update({"HOME": str(self.root / "home"), "XDG_STATE_HOME": str(self.root / "state"),
                    "MEM_STORE": str(self.root / "store"), "MEM_EXCHANGE_AUTO": "0", "TMPDIR": "/tmp",
                    "MEM_RECALL_EVENTS": str(self.root / "events.jsonl"),
                    "PYTHONPATH": str(self.fakelibs),
                    session_env()["claude"][0]: SESSION})
        env.update(extra)
        return env

    def mem(self, *args, **env):
        done = subprocess.run([sys.executable, str(MEM), *args], cwd=self.root / "project",
                              env=self.env(**env), text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def add(self, body, headline=None, *topics):
        self.n += 1
        args = ["add", "durable", "preference", body, "--scope", "global",
                "--source", f"embed-fixture-{self.n}"]
        if headline:
            args += ["--headline", headline]
        for topic in topics:
            args += ["--topic", topic]
        self.mem(*args)
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            row = con.execute("SELECT id FROM records WHERE source=?",
                              (f"embed-fixture-{self.n}",)).fetchone()
        return row[0]

    def seed(self):
        """A matches the query headline only (FTS bucket 0); B matches the body
        terms but ranks below the limit; C is unrelated."""
        self.a = self.add("gamma delta epsilon zeta eta theta iota kappa lambda",
                          headline="alpha beta report")
        self.b = self.add("note about pairing things alpha beta alpha beta alpha beta alpha beta",
                          headline="plain note")
        self.c = self.add("zebra yoyo xylophone walnut umbrella violet",
                          headline="unrelated thing")

    def enabled(self, **extra):
        return {"MEM_EMBEDDING_RECALL": "1",
                "MEM_EMBEDDING_MODEL_DIR": str(self.root / "model"), **extra}

    def embedding_rows(self):
        db = self.root / "store" / "memory.db"
        if not db.exists():
            return []
        with sqlite3.connect(db) as con:
            found = con.execute(
                "SELECT name FROM sqlite_master WHERE name='record_embeddings'").fetchone()
            if not found:
                return []
            return con.execute("SELECT record_id FROM record_embeddings").fetchall()

    def test_off_by_default_output_is_plain_fts(self):
        self.seed()
        out = self.mem("recall", "alpha beta", "--limit", "1").stdout
        self.assertIn(self.a, out)
        self.assertNotIn(self.b, out)
        self.assertNotIn("임베딩 이웃", out)
        self.assertEqual(self.embedding_rows(), [])

    def test_enabled_appends_one_marked_neighbor_and_fills_lazily(self):
        self.seed()
        out = self.mem("recall", "alpha beta", "--limit", "1", **self.enabled()).stdout
        self.assertIn(self.a, out)
        self.assertIn(f"{self.b} (임베딩 이웃)", out)
        self.assertNotIn(self.c, out)
        filled = {row[0] for row in self.embedding_rows()}
        self.assertIn(self.b, filled)

    def test_enabled_json_marks_only_the_neighbor(self):
        self.seed()
        out = self.mem("recall", "alpha beta", "--limit", "1", "--json",
                       **self.enabled()).stdout
        results = {row["id"]: row for row in json.loads(out)["results"]}
        self.assertEqual(results[self.a].get("embedding_neighbor", False), False)
        self.assertTrue(results[self.b]["embedding_neighbor"])

    def test_under_a_head_a_neighbor_the_words_matched_says_so(self):
        a = self.add("gamma delta epsilon zeta eta theta iota kappa lambda",
                     "alpha beta report", "field:lab")
        b = self.add("note about pairing things alpha beta alpha beta alpha beta alpha beta",
                     "plain note", "field:lab")
        out = self.mem("recall", "alpha beta", "--head", "lab", "--limit", "1", "--json",
                       **self.enabled()).stdout
        results = {row["id"]: row for row in json.loads(out)["results"]}
        self.assertEqual(results[a]["word_match"], True)
        self.assertTrue(results[b]["embedding_neighbor"])
        self.assertEqual(results[b]["word_match"], True)   # matched, only past the limit

    def test_broken_runtime_falls_back_to_the_off_output(self):
        self.seed()
        off = self.mem("recall", "alpha beta", "--limit", "1").stdout
        broken = self.mem("recall", "alpha beta", "--limit", "1",
                          **self.enabled(FAKE_ONNX_BROKEN="1")).stdout
        self.assertEqual(broken, off)

    def test_missing_model_dir_falls_back_too(self):
        self.seed()
        off = self.mem("recall", "alpha beta", "--limit", "1").stdout
        # The "model dir" is an existing file: ensuring/downloading into it
        # fails before any network access, so recall stays FTS-only.
        missing = self.mem("recall", "alpha beta", "--limit", "1",
                           MEM_EMBEDDING_RECALL="1",
                           MEM_EMBEDDING_MODEL_DIR=str(self.root / "model" / "model.onnx")).stdout
        self.assertEqual(missing, off)


    def test_no_touch_enabled_never_downloads_or_writes(self):
        self.seed()
        model_dir = self.root / "no-model"
        off = self.mem("recall", "alpha beta", "--limit", "1", "--no-touch").stdout
        out = self.mem("recall", "alpha beta", "--limit", "1", "--no-touch",
                       MEM_EMBEDDING_RECALL="1",
                       MEM_EMBEDDING_MODEL_DIR=str(model_dir)).stdout
        self.assertEqual(out, off)
        self.assertFalse(model_dir.exists())
        self.assertEqual(self.embedding_rows(), [])

    def test_changed_body_is_reembedded_and_found_again(self):
        self.seed()
        first = self.mem("recall", "alpha beta", "--limit", "1", **self.enabled()).stdout
        self.assertIn(f"{self.b} (임베딩 이웃)", first)
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            sha_before = con.execute(
                "SELECT text_sha256 FROM record_embeddings WHERE record_id=?",
                (self.b,)).fetchone()[0]
        self.mem("add", "durable", "preference",
                 "alpha beta " * 12 + "newly refreshed alpha beta",
                 "--scope", "global", "--source", "embed-fixture-2",
                 "--headline", "plain note")
        second = self.mem("recall", "alpha beta", "--limit", "1", **self.enabled()).stdout
        self.assertIn(f"{self.b} (임베딩 이웃)", second)
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            sha_after = con.execute(
                "SELECT text_sha256 FROM record_embeddings WHERE record_id=?",
                (self.b,)).fetchone()[0]
        self.assertNotEqual(sha_before, sha_after)

    def test_slow_download_hits_the_deadline_and_stays_fts_only(self):
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class SlowHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "100000000")
                self.end_headers()
                # A slow drip that never pauses long: every single read
                # returns, so only a whole-download deadline can stop it
                # (256 KiB at this rate takes over 50 seconds).
                stop = time.monotonic() + 120
                try:
                    while time.monotonic() < stop:
                        self.wfile.write(b"x" * 1024)
                        self.wfile.flush()
                        time.sleep(0.2)
                except OSError:
                    pass

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.seed()
        off = self.mem("recall", "alpha beta", "--limit", "1").stdout
        started = time.monotonic()
        out = self.mem("recall", "alpha beta", "--limit", "1",
                       MEM_EMBEDDING_RECALL="1",
                       MEM_EMBEDDING_MODEL_DIR=str(self.root / "slow-model"),
                       MEM_EMBEDDING_MODEL_BASE=
                       f"http://127.0.0.1:{server.server_address[1]}/").stdout
        elapsed = time.monotonic() - started
        self.assertEqual(out, off)
        self.assertLess(elapsed, 40)
        leftovers = list((self.root / "slow-model").glob("*.part")) \
            if (self.root / "slow-model").exists() else []
        self.assertEqual(leftovers, [])

    def test_locked_cache_write_is_skipped_without_stalling(self):
        import time
        self.seed()
        self.mem("recall", "alpha beta", "--limit", "1", **self.enabled())
        self.add("note about pairing things alpha beta alpha beta alpha beta",
                 headline="plain note")
        db = self.root / "store" / "memory.db"
        holder = sqlite3.connect(db)
        holder.execute("BEGIN IMMEDIATE")
        try:
            subprocess.run([sys.executable, str(MEM), "recall", "alpha beta", "--limit", "1"],
                           cwd=self.root / "project", env=self.env(),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
            off_started = time.monotonic()
            locked_off = subprocess.run(
                [sys.executable, str(MEM), "recall", "alpha beta", "--limit", "1"],
                cwd=self.root / "project", env=self.env(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
            off_elapsed = time.monotonic() - off_started
            on_started = time.monotonic()
            locked_on = subprocess.run(
                [sys.executable, str(MEM), "recall", "alpha beta", "--limit", "1"],
                cwd=self.root / "project", env=self.env(**self.enabled()),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
            on_elapsed = time.monotonic() - on_started
        finally:
            holder.rollback()
            holder.close()
        self.assertEqual(locked_off.returncode, 0, locked_off.stderr)
        self.assertEqual(locked_on.returncode, 0, locked_on.stderr)
        self.assertIn(self.a.encode(), locked_on.stdout)
        self.assertLess(on_elapsed, off_elapsed + 3.0,
                        f"off={off_elapsed:.1f}s on={on_elapsed:.1f}s")

    def test_delete_removes_the_embedding_row(self):
        self.seed()
        self.mem("recall", "alpha beta", "--limit", "1", **self.enabled())
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            self.assertIsNotNone(con.execute(
                "SELECT 1 FROM record_embeddings WHERE record_id=?", (self.c,)).fetchone())
        self.mem("delete", self.c)
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            self.assertIsNone(con.execute(
                "SELECT 1 FROM record_embeddings WHERE record_id=?", (self.c,)).fetchone())


if __name__ == "__main__":
    unittest.main()
