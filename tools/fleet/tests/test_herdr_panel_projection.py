"""The shell keeps the answer-wait mark of its window's Herdr title current."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools"))
from fleet import herdr_projection as projection


class HerdrPanelProjectionTest(unittest.TestCase):
    def setUp(self):
        self.binding = dict(harness="codex", sid="current", host_pid=101,
                            native_pid=102, incarnation="current-incarnation")

    def test_only_the_window_this_session_holds_is_written_to(self):
        waits = {"items": [], "by_session": {}}
        for joined, worker, sends in (((self.binding, None), False, 1), ((self.binding, None), True, 0),
                                      ((None, "target-identity-changed"), False, 0), ((None, None), False, 0)):
            with self.subTest(joined=joined, worker=worker):
                check = mock.Mock(return_value=joined)
                with mock.patch.dict(sys.modules, {"_hearting_panel_peer_steward": SimpleNamespace(_pane_shell_binding_result=check)}), \
                        mock.patch.object(projection, "_TITLE_LAST", None), \
                        mock.patch.object(projection, "is_worker", return_value=worker), \
                        mock.patch.object(projection.shutil, "which", return_value="herdr"), \
                        mock.patch.object(projection, "_metadata_command", return_value=["title"]), \
                        mock.patch.object(projection, "_send_projection") as send:
                    projection.follow_wait(self.binding, waits, pane_id="private:p1")
                self.assertEqual(send.call_count, sends)
                if not worker:
                    check.assert_called_once_with("private:p1", "codex", "current", expected=self.binding)

    def test_the_title_follows_the_wait_without_a_word_in_the_window(self):
        peer = SimpleNamespace(_pane_shell_binding_result=mock.Mock(return_value=(self.binding, None)))
        def waits(*sids):
            return {"items": [{"id": "q-" + sid} for sid in sids],
                    "by_session": {("claude", sid): ["q-" + sid] for sid in sids}}
        exits, sent = [], []
        def send(command, observed):
            sent.append(command[command.index("--title") + 1])
            observed["metadata_report"] = exits.pop(0) if exits else "exit0"
        binding = {**self.binding, "harness": "claude", "sid": "window"}
        def drawn(view, held="window"):
            sent.clear()
            projection.follow_wait(binding, view, held=held, pane_id="private:p1")
            return list(sent)
        with mock.patch.dict(sys.modules, {"_hearting_panel_peer_steward": peer}), \
                mock.patch.object(projection, "_TITLE_LAST", None), \
                mock.patch.object(projection, "is_worker", return_value=False), \
                mock.patch.object(projection.shutil, "which", return_value="herdr"), \
                mock.patch.object(projection, "is_steward", return_value=False), \
                mock.patch.object(projection, "resolve_tag", return_value="ab"), \
                mock.patch.object(projection, "session_title", side_effect=lambda _harness, sid: "about " + sid), \
                mock.patch.object(projection, "_formatter_overrides", return_value=(None, None)), \
                mock.patch.object(projection, "_human_waits", return_value=SimpleNamespace(
                    ui_translator=lambda: lambda _key: "WAIT")), \
                mock.patch.object(projection, "_send_projection", side_effect=send):
            plain, marked = "[ab] claude about window", "[ab] claude WAIT about window"
            self.assertEqual([drawn(waits()), drawn(waits())], [[plain], []])            # the panel is new; nothing changed
            self.assertEqual([drawn(waits("window")), drawn(waits("window"))], [[marked], []])
            self.assertEqual(drawn({}), [])                                             # a view that tells no wait
            exits[:] = ["timeout"]
            self.assertEqual([drawn(waits()), drawn(waits()), drawn(waits())], [[plain], [plain], []])
            # A window that shows a conversation sent to the background keeps that one's title, whichever of them waits.
            self.assertEqual(drawn(waits(), "behind"), ["[ab] claude about behind"])
            self.assertEqual(drawn(waits("behind"), "behind"), ["[ab] claude WAIT about behind"])
            self.assertEqual(drawn(waits(), "behind"), ["[ab] claude about behind"])


if __name__ == "__main__":
    unittest.main()
