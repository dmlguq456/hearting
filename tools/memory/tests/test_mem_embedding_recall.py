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

    def add(self, body, headline=None):
        self.n += 1
        args = ["add", "durable", "preference", body, "--scope", "global",
                "--source", f"embed-fixture-{self.n}"]
        if headline:
            args += ["--headline", headline]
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


if __name__ == "__main__":
    unittest.main()
