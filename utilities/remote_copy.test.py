#!/usr/bin/env python3
"""stage-dispatch REMOTE-COPY-CONTRACT: a local restore check reaches no remote; a remote copy only within budget.

Every remote here is a counting HTTP server on loopback with fixture tokens. The transports are the
two shapes the 12-15 incident used: a CLI export and a library sync script (initial and final sync,
its own retries and a child process). No real service, account or credential is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import datetime
import fcntl
import http.server
import importlib.util
import json
import select
import shutil
import signal
import socket
import sqlite3
import subprocess
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL = HERE / "remote-copy.py"
_spec = importlib.util.spec_from_file_location("remote_copy_under_test", TOOL)
RC = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(RC)

# The incident's numbers: the full copy and an organization budget it did not fit.
FULL_COPY = 3_135_635_456
REMAINING = 3_000_000_000

LIB = '''
import json, os, urllib.request
class Database:
    def __init__(self, url, token):
        self.url, self.token = url, token
    def sync(self, kind):
        request = urllib.request.Request(self.url + "/sync/" + kind, headers={"Authorization": "Bearer " + str(self.token)})
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.read()
'''

CLI = '''#!/usr/bin/env python3
import json, os, sys, urllib.request
from pathlib import Path
settings = Path(os.environ.get("HOME", "/nonexistent")) / ".fixture-db" / "settings.json"
token = os.environ.get("FIXTURE_DB_TOKEN") or (json.loads(settings.read_text())["token"] if settings.exists() else None)
url = os.environ.get("FIXTURE_DB_URL", "http://127.0.0.1:9")
request = urllib.request.Request(url + "/export/" + sys.argv[-1], headers={"Authorization": "Bearer " + str(token)})
with urllib.request.urlopen(request, timeout=3) as response:
    Path(os.environ.get("FIXTURE_OUT", "export.bin")).write_bytes(response.read())
'''

# The library script of the incident: initial sync, copy, final sync, retries, and a child process.
REHEARSAL = '''
import json, os, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fixture_sync_lib as lib
settings = Path(os.environ.get("HOME", "/nonexistent")) / ".fixture-db" / "settings.json"
seen = {"token_env": bool(os.environ.get("FIXTURE_DB_TOKEN")), "settings_visible": settings.exists(),
        "errors": [], "synced": 0}
token = os.environ.get("FIXTURE_DB_TOKEN") or (json.loads(settings.read_text())["token"] if settings.exists() else None)
db = lib.Database(os.environ.get("FIXTURE_DB_URL", "http://127.0.0.1:9"), token)
for kind in ("initial", "final"):
    for attempt in range(3):
        try:
            db.sync(kind)
            seen["synced"] += 1
            break
        except Exception as exc:
            seen["errors"].append(type(exc).__name__)
            time.sleep(0.05)
child = subprocess.run([sys.executable, "-c", "import os,urllib.request;urllib.request.urlopen(os.environ.get('FIXTURE_DB_URL','http://127.0.0.1:9')+'/child',timeout=3)"], capture_output=True)
seen["child_exit"] = child.returncode
cli = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixture-db"), "export", "db-1"], capture_output=True)
seen["cli_exit"] = cli.returncode
Path(os.environ.get("FIXTURE_REPORT", "report.json")).write_text(json.dumps(seen))
sys.exit(0 if seen["synced"] == 2 else 1)
'''

READER = '''#!/usr/bin/env python3
import json, os, sys, time, datetime
from pathlib import Path
state = json.loads(Path(os.environ["FIXTURE_QUOTA"]).read_text())
if state.get("fail"):
    sys.exit(5)
def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()
now = time.time()
out = {"provider": os.environ["REMOTE_COPY_PROVIDER"], "organization": os.environ["REMOTE_COPY_ORGANIZATION"],
       "target": state.get("target", os.environ["REMOTE_COPY_TARGET"]), "unit": state.get("unit", "bytes"),
       "remaining_bytes": state["remaining"], "observed_at": iso(now + state.get("observed_offset", 0)),
       "period_start": iso(now - 86400), "period_end": iso(now + state.get("period_left", 86400))}
if state.get("cap") is not None:
    out["enforced_cap_bytes"] = state["cap"]
print(json.dumps(out))
'''


class CountingServer:
    def __init__(self):
        self.calls = []
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                owner.calls.append(self.path)
                body = b"x" * 64
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def isolation_works():
    if not shutil.which("bwrap"):
        return False
    probe = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                            "--unshare-net", "--", "/bin/true"], capture_output=True)
    return probe.returncode == 0


class RemoteCopyBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="remote-copy-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.server = CountingServer()
        self.addCleanup(self.server.close)
        self.home = self.tmp / "home"
        (self.home / ".fixture-db").mkdir(parents=True)
        (self.home / ".fixture-db" / "settings.json").write_text(json.dumps({"token": "fixture-prod-token"}))
        self.work = self.home / "restore-check"
        self.work.mkdir()
        (self.work / "fixture_sync_lib.py").write_text(LIB)
        (self.work / "fixture-db").write_text(CLI)
        (self.work / "fixture-db").chmod(0o755)
        (self.work / "rehearsal.py").write_text(REHEARSAL)
        reader = self.tmp / "reader.py"
        reader.write_text(READER)
        reader.chmod(0o755)
        self.quota = self.tmp / "quota.json"
        self.config = self.tmp / "remote-copy.json"
        self.state = self.tmp / "state"
        self.config.write_text(json.dumps({"schema_version": 1, "providers": [
            {"provider": "fixture-db", "organization": "org-a", "quota_reader": [sys.executable, str(reader)],
             "max_age_seconds": 300, "settle_lag_seconds": 600, "reserve_margin_bytes": 0}]}))
        self.env = {**os.environ, "HOME": str(self.home), "FIXTURE_DB_URL": self.server.url,
                    "FIXTURE_DB_TOKEN": "fixture-prod-token", "FIXTURE_QUOTA": str(self.quota),
                    "REMOTE_COPY_CONFIG": str(self.config), "REMOTE_COPY_STATE": str(self.state)}

    def set_quota(self, **values):
        self.quota.write_text(json.dumps(values))

    def run_tool(self, *argv, env=None, cwd=None):
        return subprocess.run([sys.executable, str(TOOL), *argv], env=env or self.env, cwd=cwd or self.work,
                              capture_output=True, text=True, timeout=60)

    def receipt(self, done):
        lines = [line for line in done.stderr.splitlines() if line.startswith("remote-copy: ")]
        self.assertTrue(lines, done.stderr)
        return json.loads(lines[-1][len("remote-copy: "):])

    def transports(self):
        return {"cli": [sys.executable, str(self.work / "fixture-db"), "export", "db-1"],
                "library": [sys.executable, str(self.work / "rehearsal.py")]}

    def fetch(self, transport, *, target="db-1", provider="fixture-db", organization="org-a", env=None):
        return self.run_tool("fetch", "--provider", provider, "--organization", organization, "--target", target,
                             "--", *self.transports()[transport], env=env)


@unittest.skipUnless(isolation_works(), "this host cannot start a bubblewrap network namespace")
class IsolateTest(RemoteCopyBase):
    def test_direct_run_reaches_the_remote_but_isolated_run_reaches_nothing(self):
        # Before: what the 12-15 run did, the library script straight from a shell.
        direct = subprocess.run([sys.executable, "rehearsal.py"], cwd=self.work, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(direct.returncode, 0, direct.stderr)
        reached = list(self.server.calls)
        self.assertIn("/sync/initial", reached)
        self.assertIn("/sync/final", reached)
        self.assertIn("/child", reached)
        self.assertIn("/export/db-1", reached)
        self.server.calls.clear()
        # After: the same script, its library, its retries, its child and the CLI, all isolated.
        done = self.run_tool("isolate", "--keep-env", "FIXTURE_DB_URL", "--", sys.executable, "rehearsal.py")
        receipt = self.receipt(done)
        self.assertEqual((receipt["isolation"], receipt["network_interfaces"], receipt["home"]),
                         ("os-netns", ["lo"], "private-empty"))
        self.assertEqual(self.server.calls, [], "no remote call from the library, a retry, a child or the CLI")
        seen = json.loads((self.work / "report.json").read_text())
        self.assertEqual(seen["synced"], 0)
        self.assertEqual(len(seen["errors"]), 6, "every retry of both syncs failed inside the namespace")
        self.assertNotEqual(seen["child_exit"], 0)
        self.assertNotEqual(seen["cli_exit"], 0)
        self.assertFalse(seen["token_env"], "the production token is not passed")
        self.assertFalse(seen["settings_visible"], "the CLI settings in HOME are hidden")
        self.assertEqual(done.returncode, 1, "the command's own exit code is returned")

    def test_local_restore_check_runs(self):
        source = self.work / "copy.db"
        con = sqlite3.connect(source)
        con.executescript("CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT);"
                          "INSERT INTO notes(body) VALUES ('a'),('b'),('c');")
        con.commit()
        con.close()
        script = textwrap.dedent('''
            import sqlite3, shutil
            shutil.copy("copy.db", "restored.db")
            con = sqlite3.connect("restored.db")
            assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            print("rows", con.execute("SELECT count(*) FROM notes").fetchone()[0])
        ''')
        done = self.run_tool("isolate", "--", sys.executable, "-c", script)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("rows 3", done.stdout)
        self.assertTrue((self.work / "restored.db").exists(), "the working folder is writable")
        self.assertEqual(self.server.calls, [])

    def test_concurrent_isolated_runs_reach_nothing(self):
        procs = [subprocess.Popen([sys.executable, str(TOOL), "isolate", "--keep-env", "FIXTURE_DB_URL", "--",
                                   sys.executable, "rehearsal.py"], cwd=self.work, env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        for proc in procs:
            proc.communicate(timeout=60)
        self.assertEqual(self.server.calls, [])

    def test_file_sockets_under_run_and_tmp_are_hidden(self):
        # The runner can place the explicitly bound work folder under /tmp.
        # Its mount ancestors must be visible, but even a sibling socket must not be.
        expected = {"/run": set(), "/tmp": {"home"}}
        for parent in expected:
            if self.work.is_relative_to(parent):
                expected[parent].add(self.work.relative_to(parent).parts[0])
        with tempfile.TemporaryDirectory(dir="/tmp") as folder, socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(Path(folder) / "probe.sock"))
            done = self.run_tool("isolate", "--", sys.executable, "-c",
                                 "import json,os; print(json.dumps({p:os.listdir(p) for p in ('/run','/tmp')}))")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual({p: set(names) for p, names in json.loads(done.stdout).items()}, expected)
        self.assertEqual(self.receipt(done)["unix_sockets"], "run-and-tmp-hidden")

    def test_folder_covering_home_is_refused(self):
        done = self.run_tool("isolate", "--cwd", str(self.home), "--", "/bin/true")
        self.assertEqual(done.returncode, RC.EXIT_UNAVAILABLE)
        self.assertEqual(self.receipt(done)["reason"], "isolation-root-covers-home")


class IsolationUnavailableTest(RemoteCopyBase):
    def test_without_bubblewrap_nothing_runs(self):
        marker = self.work / "ran.txt"
        env = {**self.env, "REMOTE_COPY_BWRAP": ""}
        done = self.run_tool("isolate", "--", "/bin/sh", "-c", f"touch {marker}", env=env)
        self.assertEqual(done.returncode, RC.EXIT_UNAVAILABLE)
        receipt = self.receipt(done)
        self.assertEqual((receipt["reason"], receipt["ran"]), ("isolation-unavailable", False))
        self.assertFalse(marker.exists(), "an unconfirmed namespace never runs the command")

    def test_a_namespace_that_fails_to_start_runs_nothing(self):
        fake = self.tmp / "bwrap"
        fake.write_text("#!/bin/sh\nexit 1\n")
        fake.chmod(0o755)
        marker = self.work / "ran.txt"
        done = self.run_tool("isolate", "--", "/bin/sh", "-c", f"touch {marker}",
                             env={**self.env, "REMOTE_COPY_BWRAP": str(fake)})
        self.assertEqual(done.returncode, RC.EXIT_UNAVAILABLE)
        self.assertFalse(marker.exists())

    def test_a_namespace_with_a_real_interface_runs_nothing(self):
        fake = self.tmp / "bwrap"
        # A launcher that does not isolate: it runs the probe on the host network.
        fake.write_text("#!/bin/sh\nwhile [ \"$1\" != -- ]; do shift; done; shift\n"
                        "if [ \"$1\" = /bin/sh ]; then printf 'lo\\neth0\\n--home--\\n'; exit 0; fi\nexec \"$@\"\n")
        fake.chmod(0o755)
        marker = self.work / "ran.txt"
        done = self.run_tool("isolate", "--", "/bin/sh", "-c", f"touch {marker}",
                             env={**self.env, "REMOTE_COPY_BWRAP": str(fake)})
        self.assertEqual(done.returncode, RC.EXIT_UNAVAILABLE)
        self.assertEqual(self.receipt(done)["interfaces"], ["eth0", "lo"])
        self.assertFalse(marker.exists())


class InheritedNamespaceTest(RemoteCopyBase):
    """Inside a sandbox that already holds loopback alone (Codex's), bubblewrap cannot nest."""

    @unittest.skipUnless(isolation_works(), "this host cannot start a bubblewrap network namespace")
    def test_an_outer_loopback_only_namespace_is_observed_and_used(self):
        outer = ["bwrap", "--die-with-parent", "--unshare-net", "--ro-bind", "/", "/", "--dev", "/dev",
                 "--proc", "/proc", "--bind", str(self.tmp), str(self.tmp), "--"]
        env = {**self.env, "REMOTE_COPY_BWRAP": ""}       # no nested bubblewrap in there
        done = subprocess.run([*outer, sys.executable, str(TOOL), "isolate", "--keep-env", "FIXTURE_DB_URL", "--",
                               sys.executable, "rehearsal.py"], cwd=self.work, env=env, capture_output=True,
                              text=True, timeout=60)
        receipt = self.receipt(done)
        self.assertEqual((receipt["isolation"], receipt["home"], receipt["network_interfaces"]),
                         ("inherited-netns", "private-env", ["lo"]))
        self.assertEqual(self.server.calls, [])
        seen = json.loads((self.work / "report.json").read_text())
        self.assertFalse(seen["token_env"], "the environment is still the allow-list")
        self.assertFalse(seen["settings_visible"], "HOME points to an empty private folder")

    def test_a_real_interface_in_the_own_namespace_still_refuses(self):
        import argparse
        from unittest import mock
        marker = self.work / "ran.txt"
        args = argparse.Namespace(command=["/bin/sh", "-c", f"touch {marker}"], cwd=str(self.work), writable=[],
                                  read=[], keep_env=[], receipt=str(self.tmp / "receipt.json"))
        with mock.patch.object(RC, "_bwrap", return_value=None), \
                mock.patch.object(RC, "current_interfaces", return_value=["eth0", "lo"]):
            self.assertEqual(RC.isolate(args), RC.EXIT_UNAVAILABLE)
        self.assertFalse(marker.exists())
        with mock.patch.object(RC, "_bwrap", return_value=None), \
                mock.patch.object(RC, "current_interfaces", return_value=["lo"]):
            self.assertEqual(RC.isolate(args), 0)
        self.assertTrue(marker.exists())
        self.assertEqual(json.loads((self.tmp / "receipt.json").read_text())["isolation"], "inherited-netns")


class FetchRefusalTest(RemoteCopyBase):
    """Unknown, insufficient, stale, expired or unenforced: neither transport calls the remote."""

    def assert_refused_for_both(self, reason, env=None):
        for transport in ("cli", "library"):
            with self.subTest(transport=transport):
                done = self.fetch(transport, env=env)
                self.assertEqual(done.returncode, RC.EXIT_REFUSED, done.stderr)
                receipt = self.receipt(done)
                self.assertEqual(receipt["reason"], reason)
                self.assertEqual(receipt["remote_calls_started"], 0)
        self.assertEqual(self.server.calls, [])

    def test_no_configured_reader(self):
        self.assert_refused_for_both("quota-source-unknown", env={**self.env, "REMOTE_COPY_CONFIG": str(self.tmp / "none.json")})

    def test_other_organization_has_no_reader(self):
        self.set_quota(remaining=REMAINING, cap=1000)
        for transport in ("cli", "library"):
            done = self.fetch(transport, organization="org-b")
            self.assertEqual(self.receipt(done)["reason"], "quota-source-unknown")
        self.assertEqual(self.server.calls, [])

    def test_reader_failure(self):
        self.set_quota(fail=True, remaining=REMAINING)
        self.assert_refused_for_both("quota-read-failed")

    def test_full_copy_larger_than_the_remaining_budget(self):
        # The display size (98MB) is no input: only the provider-enforced cap is reserved.
        self.set_quota(remaining=REMAINING, cap=FULL_COPY)
        self.assert_refused_for_both("quota-insufficient")

    def test_stale_reading(self):
        self.set_quota(remaining=REMAINING, cap=1000, observed_offset=-3600)
        self.assert_refused_for_both("quota-stale")

    def test_expired_period(self):
        self.set_quota(remaining=REMAINING, cap=1000, period_left=-10)
        self.assert_refused_for_both("quota-period-expired")

    def test_no_enforced_cap(self):
        self.set_quota(remaining=REMAINING, cap=None)
        self.assert_refused_for_both("transfer-cap-unenforceable")

    def test_reading_for_another_target(self):
        self.set_quota(remaining=REMAINING, cap=1000, target="other-db")
        self.assert_refused_for_both("quota-target-mismatch")

    def test_other_unit(self):
        self.set_quota(remaining=REMAINING, cap=1000, unit="rows")
        self.assert_refused_for_both("quota-unit-unsupported")

    def test_unreadable_ledger(self):
        self.set_quota(remaining=REMAINING, cap=1000)
        ledger, _lock = RC._ledger_paths("fixture-db", "org-a")
        self.state.mkdir(parents=True)
        (self.state / ledger.name).write_text("{broken")
        self.assert_refused_for_both("reservation-ledger-unreadable")


class FetchAllowedTest(RemoteCopyBase):
    def test_within_budget_both_transports_run_once(self):
        self.set_quota(remaining=REMAINING, cap=500_000_000)
        done = self.fetch("cli")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.server.calls, ["/export/db-1"])
        receipt = self.receipt(done)
        self.assertEqual((receipt["outcome"], receipt["enforced_cap_bytes"]), ("ran", 500_000_000))
        self.server.calls.clear()
        done = self.fetch("library")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(sorted(self.server.calls), ["/child", "/export/db-1", "/sync/final", "/sync/initial"])
        self.assertEqual(self.receipt(done)["held_bytes"], 500_000_000, "the first run's reservation is still held")

    def test_concurrent_runs_share_one_budget(self):
        self.set_quota(remaining=REMAINING, cap=2_000_000_000)
        slow = self.work / "slow.py"
        slow.write_text("import os,time,urllib.request\nurllib.request.urlopen(os.environ['FIXTURE_DB_URL']+'/slow',timeout=3)\ntime.sleep(3)\n")
        command = [sys.executable, str(TOOL), "fetch", "--provider", "fixture-db", "--organization", "org-a",
                   "--target", "db-1", "--", sys.executable, str(slow)]
        procs = [subprocess.Popen(command, cwd=self.work, env=self.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) for _ in range(2)]
        results = [proc.communicate(timeout=60) + (proc.returncode,) for proc in procs]
        codes = sorted(code for _out, _err, code in results)
        self.assertEqual(codes, [0, RC.EXIT_REFUSED])
        refused = next(err for _out, err, code in results if code == RC.EXIT_REFUSED)
        self.assertIn('"reason": "quota-insufficient"', refused)
        self.assertEqual(self.server.calls, ["/slow"], "only one of the two reached the remote")

    def test_retry_with_another_client_waits_for_a_later_reading(self):
        self.set_quota(remaining=REMAINING, cap=2_000_000_000)
        failing = self.work / "incompatible.py"
        failing.write_text("import os,sys,urllib.request\nurllib.request.urlopen(os.environ['FIXTURE_DB_URL']+'/handshake',timeout=3)\nsys.exit(1)\n")
        first = self.run_tool("fetch", "--provider", "fixture-db", "--organization", "org-a", "--target", "db-1",
                              "--", sys.executable, str(failing))
        self.assertEqual(first.returncode, 1)
        self.assertEqual(self.server.calls, ["/handshake"])
        # The 12-15 retry with another client: same organization budget, usage of the first unknown.
        retry = self.fetch("library")
        self.assertEqual(retry.returncode, RC.EXIT_REFUSED)
        self.assertEqual(self.receipt(retry)["reason"], "quota-insufficient")
        self.assertEqual(self.receipt(retry)["held_bytes"], 2_000_000_000)
        self.assertEqual(self.server.calls, ["/handshake"], "the retry called nothing")
        # A reading observed after the end plus the settling lag releases it.
        config = json.loads(self.config.read_text())
        config["providers"][0]["settle_lag_seconds"] = 0
        self.config.write_text(json.dumps(config))
        time.sleep(1.1)
        again = self.fetch("library")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.receipt(again)["held_bytes"], 0)

    def test_a_vanished_run_is_ended_and_still_held(self):
        self.set_quota(remaining=REMAINING, cap=2_000_000_000)
        ledger, _lock = RC._ledger_paths("fixture-db", "org-a")
        self.state.mkdir(parents=True)
        (self.state / ledger.name).write_text(json.dumps({"schema_version": 1, "provider": "fixture-db",
            "organization": "org-a", "reservations": [{"id": "rsv-gone", "state": "running", "cap_bytes": 2_000_000_000,
            "started_at": time.time() - 30, "period_end": time.time() + 86400, "pid": 2 ** 22 - 3, "pid_start": "1"}]}))
        done = self.fetch("cli")
        self.assertEqual(self.receipt(done)["reason"], "quota-insufficient")
        self.assertEqual(self.server.calls, [])
        kept = json.loads((self.state / ledger.name).read_text())["reservations"][0]
        self.assertEqual((kept["state"], kept["end_observed"]), ("ended", "process-gone"))


class FetchLifetimeTest(RemoteCopyBase):
    """A reservation lives as long as its transfer, whatever happens to the managing process."""

    def setUp(self):
        super().setUp()
        self.set_quota(remaining=REMAINING, cap=2_000_000_000)
        config = json.loads(self.config.read_text())
        config["providers"][0]["settle_lag_seconds"] = 0
        self.config.write_text(json.dumps(config))
        self.transfer = self.work / "transfer.py"
        self.transfer.write_text("import os,time,urllib.request\n"
                                 "for _ in range(150):\n"
                                 "    urllib.request.urlopen(os.environ['FIXTURE_DB_URL']+'/chunk',timeout=3)\n"
                                 "    time.sleep(0.2)\n")

    def start_fetch(self, *command):
        # Files, not pipes: a surviving transfer would hold a pipe open and hide the manager's end.
        self.err_path = self.tmp / f"fetch-{len(self.server.calls)}-{time.time_ns()}.err"
        self.err_file = open(self.err_path, "w")
        self.addCleanup(self.err_file.close)
        return subprocess.Popen([sys.executable, str(TOOL), "fetch", "--provider", "fixture-db", "--organization",
                                 "org-a", "--target", "db-1", "--", *command], cwd=self.work, env=self.env,
                                stdout=subprocess.DEVNULL, stderr=self.err_file)

    def wait_calls(self, count, timeout=20):
        end = time.time() + timeout
        while len(self.server.calls) < count and time.time() < end:
            time.sleep(0.05)
        self.assertGreaterEqual(len(self.server.calls), count)

    def ledger_rows(self):
        ledger, _lock = RC._ledger_paths("fixture-db", "org-a")
        return json.loads((self.state / ledger.name).read_text())["reservations"]

    def transfer_pids(self):
        found = subprocess.run(["pgrep", "-f", str(self.transfer)], capture_output=True, text=True).stdout.split()
        return [int(pid) for pid in found]

    def test_stop_between_spawn_and_registration_never_starts_transport(self):
        # Pause the manager in the exact gap after creating the group. Its child shares
        # stderr, so communicate() also waits for a possible orphan to exit.
        driver = """
import runpy, signal, subprocess, sys
for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
    signal.signal(sig, signal.SIG_DFL)
spawn = subprocess.Popen
def pause(*args, **kwargs):
    child = spawn(*args, **kwargs)
    if kwargs.get("start_new_session"):
        print("spawned", flush=True)
        sys.stdin.buffer.read(1)
    return child
subprocess.Popen = pause
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        for sig in (signal.SIGKILL, signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(signal=sig):
                command = [sys.executable, "-c", driver, str(TOOL), "fetch", "--provider", "fixture-db",
                           "--organization", "org-a", "--target", "db-1", "--", *self.transports()["cli"]]
                with subprocess.Popen(command, env=self.env, cwd=self.work, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as manager:
                    try:
                        self.assertTrue(select.select([manager.stdout], [], [], 10)[0])
                        self.assertEqual(manager.stdout.readline(), b"spawned\n")
                        _, lock = RC._ledger_paths("fixture-db", "org-a")
                        with (self.state / lock.name).open("a+b") as contender:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        manager.send_signal(sig)
                        _, err = manager.communicate(timeout=10)
                    finally:
                        if manager.poll() is None:
                            manager.kill()
                            manager.communicate(timeout=10)
                self.assertNotIn(b"Traceback", err)
                self.assertEqual(manager.returncode, -sig if sig == signal.SIGKILL else 128 + sig)
                self.assertEqual(self.server.calls, [])
        self.assertEqual(self.fetch("cli").returncode, 0)
        self.assertEqual(len(self.server.calls), 1)

    def test_registration_write_failure_does_not_start_the_client(self):
        driver = """
import runpy, sys
sys.argv.pop(0)
module = runpy.run_path(sys.argv[0])
original = module["_write_ledger"]
def fail_registration(path, value):
    if any(row.get("pgid") for row in value["reservations"]):
        raise OSError("synthetic registration failure")
    original(path, value)
module["fetch"].__globals__["_write_ledger"] = fail_registration
sys.exit(module["main"]())
"""
        done = subprocess.run([sys.executable, "-c", driver, str(TOOL), "fetch", "--provider", "fixture-db",
                               "--organization", "org-a", "--target", "db-1", "--", *self.transports()["library"]],
                              env=self.env, cwd=self.work, capture_output=True, text=True, timeout=15)
        self.assertEqual(self.server.calls, [])
        self.assertEqual(done.returncode, RC.EXIT_REFUSED, done.stderr)
        self.assertEqual(self.receipt(done)["remote_calls_started"], 0)
        self.assertEqual(self.fetch("cli").returncode, 0)

    def test_terminate_stops_the_transfer_before_the_reservation_ends(self):
        wrapper = self.start_fetch(sys.executable, str(self.transfer))
        self.wait_calls(2)
        wrapper.terminate()
        wrapper.wait(timeout=30)
        self.assertEqual(wrapper.returncode, 128 + 15, self.err_path.read_text())
        self.assertEqual(self.transfer_pids(), [], "the transfer group was stopped with its manager")
        count = len(self.server.calls)
        time.sleep(0.6)
        self.assertEqual(len(self.server.calls), count, "no remote call after the stop")
        row = self.ledger_rows()[0]
        self.assertEqual((row["state"], row["end_observed"]), ("ended", "stopped"))

    def test_killed_manager_keeps_the_reservation_while_the_transfer_runs(self):
        wrapper = self.start_fetch(sys.executable, str(self.transfer))
        self.wait_calls(2)
        wrapper.kill()                 # SIGKILL: nothing in the manager runs
        wrapper.wait(timeout=30)
        survivors = self.transfer_pids()
        self.assertTrue(survivors, "the transfer runs on in its own session")
        try:
            retry = self.fetch("library")
            receipt = self.receipt(retry)
            self.assertEqual((receipt["reason"], receipt["held_bytes"]), ("quota-insufficient", 2_000_000_000))
            self.assertEqual(self.ledger_rows()[0]["state"], "running", "its group still lives")
        finally:
            for pid in survivors:
                with __import__("contextlib").suppress(OSError):
                    os.killpg(pid, 9)
        time.sleep(1.6)
        again = self.fetch("cli")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.ledger_rows()[0]["end_observed"], "process-gone")

    def test_background_children_keep_the_reservation(self):
        wrapper = self.start_fetch("/bin/sh", "-c", f"{sys.executable} {self.transfer} & exit 0")
        self.wait_calls(2)
        self.assertIsNone(wrapper.poll(), "the manager waits for the whole group")
        retry = self.fetch("cli")
        self.assertEqual(self.receipt(retry)["reason"], "quota-insufficient")
        wrapper.terminate()
        wrapper.wait(timeout=30)
        self.assertEqual(self.transfer_pids(), [])

    def test_a_command_that_cannot_start_releases_its_reservation(self):
        missing = self.run_tool("fetch", "--provider", "fixture-db", "--organization", "org-a", "--target", "db-1",
                                "--", str(self.work / "no-such-client"))
        self.assertEqual(missing.returncode, RC.EXIT_REFUSED)
        receipt = self.receipt(missing)
        self.assertEqual((receipt["reason"], receipt["remote_calls_started"]), ("transport-start-failed", 0))
        self.assertNotIn("Traceback", missing.stderr)
        fixed = self.fetch("cli")
        self.assertEqual(fixed.returncode, 0, fixed.stderr)
        self.assertEqual(self.receipt(fixed)["held_bytes"], 0)

    def test_overrides_are_named_in_the_receipt(self):
        done = self.fetch("cli")
        self.assertEqual(self.receipt(done)["overrides"], ["REMOTE_COPY_CONFIG", "REMOTE_COPY_STATE"])


class ConfigTest(RemoteCopyBase):
    def test_margin_has_no_default(self):
        self.set_quota(remaining=REMAINING, cap=1000)
        config = json.loads(self.config.read_text())
        del config["providers"][0]["reserve_margin_bytes"]
        self.config.write_text(json.dumps(config))
        done = self.fetch("cli")
        receipt = self.receipt(done)
        self.assertEqual(receipt["reason"], "quota-source-unknown")
        self.assertIn("reserve_margin_bytes", receipt["detail"])
        self.assertEqual(self.server.calls, [])

    def test_margin_is_left_free(self):
        self.set_quota(remaining=3000, cap=2000)
        config = json.loads(self.config.read_text())
        config["providers"][0]["reserve_margin_bytes"] = 1500
        self.config.write_text(json.dumps(config))
        self.assertEqual(self.receipt(self.fetch("cli"))["reason"], "quota-insufficient")
        self.assertEqual(self.server.calls, [])


class UnitTest(unittest.TestCase):
    def test_no_option_skips_the_judgment(self):
        parser_help = subprocess.run([sys.executable, str(TOOL), "fetch", "--help"], capture_output=True, text=True).stdout
        for word in ("--force", "--yes", "--approve", "--skip", "--max-bytes"):
            self.assertNotIn(word, parser_help)

    def test_settle_keeps_unsettled_and_releases_covered(self):
        now = time.time()
        entry = {"settle_lag_seconds": 600}
        ledger = {"reservations": [
            {"id": "a", "state": "ended", "cap_bytes": 5, "ended_at": now - 100, "period_end": now + 99},
            {"id": "b", "state": "ended", "cap_bytes": 7, "ended_at": now - 1000, "period_end": now + 99},
            {"id": "c", "state": "ended", "cap_bytes": 11, "ended_at": now - 10, "period_end": now - 1}]}
        held = RC.settle(ledger, {"observed_at": now}, entry, now)
        self.assertEqual(held, 5)
        self.assertEqual([row["state"] for row in ledger["reservations"]], ["ended", "settled", "settled"])


if __name__ == "__main__":
    unittest.main()
