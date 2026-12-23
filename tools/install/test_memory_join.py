import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
"""`hearting memory join` says whether the shared memory arrived; a stand-in `mem.py` answers it."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixture_env  # noqa: E402
import installer  # noqa: E402

REMOTE = "https://example.invalid/owner/repo.git"


class MemoryJoinTest(unittest.TestCase):
    def join(self, **answer):
        temp = tempfile.TemporaryDirectory(prefix="memory-join-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        mem = root / "agent-home" / "tools" / "memory" / "mem.py"
        mem.parent.mkdir(parents=True)
        said = json.dumps({"status": "ok", "migration_state": "joined", "reason": "ok", **answer})
        mem.write_text(f"print({said!r})\n", encoding="utf-8")
        env = {**fixture_env.build_environment(root, root / "agent-home"), "FLEET_NOW_LANG": "ko"}
        fixture_env.prepare_environment(env)
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out):
            code = installer.main(["memory", "join", "--remote-url", REMOTE])
        return code, [line for line in out.getvalue().splitlines() if not line.startswith("개인 설정")]

    def test_a_join_that_exchanged_reads_as_before(self):
        code, lines = self.join(sync_exit_code=0)
        self.assertEqual((code, lines[-2:]), (0, ["join: joined (ok)", "sync exit: 0"]))

    def test_an_unreachable_remote_is_no_success_and_says_what_to_do(self):
        code, lines = self.join(sync_exit_code=1, sync_reason="remote-unavailable")
        self.assertEqual(code, installer.EXIT_FAIL)
        self.assertEqual(lines[-3:-1], ["join: joined (remote-unavailable)", "sync exit: 1"])
        self.assertIn(f"{REMOTE}에 닿지 못했습니다", lines[-1])
        self.assertIn("gh auth login", lines[-1])

    def test_another_unfinished_exchange_names_its_reason(self):
        code, lines = self.join(sync_exit_code=2, sync_reason="remote-rewind")
        self.assertEqual(code, installer.EXIT_FAIL)
        self.assertIn("다 받지 못했습니다(remote-rewind)", lines[-1])


if __name__ == "__main__":
    unittest.main()
