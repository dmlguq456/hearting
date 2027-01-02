"""NVML failure fixtures use fake proc/device files; never touch a compute host."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tools.fleet import render
from tools.fleet.collectors import compute_hosts

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "utilities"))
import gpu_leases

SPEC = importlib.util.spec_from_file_location("nvml_compute", ROOT / "utilities/compute-hosts.py")
CH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CH)
ERROR = "Failed to initialize NVML: Driver/library version mismatch\nNVML library version: 580.178"


class NVMLFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name, content in {
            "proc/stat": "cpu  100 0 0 900\ncpu0 100 0 0 900\n",
            "proc/uptime": "10000 0\n", "proc/loadavg": "0 0 0\n",
            "proc/sys/kernel/random/boot_id": "fixture-boot-id\n",
            "proc/driver/nvidia/version": "NVRM version: NVIDIA UNIX Open Kernel Module  580.173.02\n",
            "var/run/reboot-required": "reboot required\n",
        }.items():
            self.write(name, content)
        for index in (0, 1):
            self.write("proc/driver/nvidia/gpus/0000:%02x:00.0/information" % index,
                       "Model: NVIDIA GeForce RTX 5090\nGPU UUID: GPU-%d\nDevice Minor: %d\n" % (index, index))
            self.write("dev/nvidia%d" % index, "")
        self.process(71, "fix", "0")
        self.process(72, "varying", "1")
        self.process(73, "fix", "0", parent=71)  # data loader, not a third training
        self.process(74, "cpu-only", "0", devices=())  # mask alone is insufficient

    def write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def process(self, pid, run, mask, parent=0, devices=(0, 1), harness="claude", mapped=None):
        self.write("proc/%d/stat" % pid,
                   "%d (python) S %d %d " % (pid, parent, pid) + "0 " * 16 + "99 0\n")
        self.write("proc/%d/status" % pid, "Uid:\t%d\t%d\t%d\t%d\n" % ((os.geteuid(),) * 4))
        key = {"claude": "CLAUDE_CODE_SESSION_ID", "codex": "CODEX_THREAD_ID",
               "opencode": "OPENCODE_SESSION_ID"}[harness]
        self.write("proc/%d/environ" % pid,
                   "HEARTING_COMPUTE_RUN_ID=%s\0CUDA_VISIBLE_DEVICES=%s\0%s=sid-exact\0" % (run, mask, key))
        self.write("proc/%d/cmdline" % pid,
                   "python\0run.py\0--engine_mode\0train\0--config\0%s.yaml\0" % run)
        self.write("proc/%d/comm" % pid, "python\n")
        if mapped is None:
            mapped = (int(mask),) if mask.isdigit() and int(mask) in devices else ()
        self.write("proc/%d/maps" % pid,
                   "".join("100-200 rw-s 0 00:00 0 /dev/nvidia%d\n" % i for i in mapped))
        base = self.root / "proc" / str(pid)
        (base / "cwd").symlink_to("/work/ProjectA")
        (base / "fd").mkdir(exist_ok=True)
        for index in devices:
            (base / "fd" / str(index + 10)).symlink_to("/dev/nvidia%d" % index)

    def probe(self, error=ERROR, overrides=None, script=None, cuda=None):
        """`cuda`: what the driver library says of each card, asked as for a run about to start."""
        real_path, real_readlink = Path, os.readlink

        def mapped_path(value, *args):
            value = str(value)
            if value in {"/proc", "/dev", "/var/run"} or value.startswith(("/proc/", "/dev/", "/var/run/")):
                return real_path(self.root / value.lstrip("/"), *args)
            return real_path(value, *args)

        def readlink(value, *args, **kwargs):
            return real_readlink(mapped_path(value), *args, **kwargs)

        def run(argv, **_given):
            if argv[0] == "nvidia-smi" or cuda is None:
                self.assertEqual(argv[0], "nvidia-smi")       # a passing look never opens a card
                return subprocess.CompletedProcess(argv, 1, "", error)
            return subprocess.CompletedProcess(argv, 0 if cuda else 1, json.dumps(cuda), "")

        script = (script or CH.PROBE_SCRIPT).split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        output = io.StringIO()
        with mock.patch("pathlib.Path", side_effect=mapped_path), \
                mock.patch("os.readlink", side_effect=readlink), \
                mock.patch("os.access", return_value=True), \
                mock.patch("subprocess.run", side_effect=run), \
                contextlib.redirect_stdout(output):
            try:
                helpers, body = script.split("\ncpu_count = os.cpu_count()", 1)
                namespace = {} if cuda is None else {"PROBE_INPUTS": {"HEARTING_GPU_MEMORY": "1"}}
                exec(compile(helpers, "<nvml-fixture-helpers>", "exec"), namespace)
                namespace.update(overrides or {})
                exec(compile("cpu_count = os.cpu_count()" + body, "<nvml-fixture>", "exec"), namespace)
            except SystemExit as exc:
                self.assertEqual(exc.code, 0)
        payload = json.loads(output.getvalue())
        # Exercise the real host JSON normalization too.
        with mock.patch.object(CH, "remote", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), "")):
            return CH.probe_host("gpu", {"ssh_host": "local"}, ssh_session_bridges=[])

    def test_managed_runs_remain_visible_with_unknown_nvml_values(self):
        host = self.probe()
        self.assertEqual([g["index"] for g in host["gpus"]], [0, 1])
        self.assertEqual([[p["pid"] for p in g["processes"]] for g in host["gpus"]], [[71], [72]])
        for gpu in host["gpus"]:
            for key in ("memory_total_mib", "memory_used_mib", "free_mib", "utilization_gpu_pct"):
                self.assertIsNone(gpu[key])
            self.assertIsNone(gpu["processes"][0]["used_memory_mib"])
            self.assertEqual(gpu["processes"][0]["session_owner"]["id"], "sid-exact")
        status = host["gpu_status"]
        self.assertEqual(status["running_count"], 2)
        self.assertEqual((status["library_version"], status["module_version"]), ("580.178", "580.173.02"))
        self.assertNotIn("재부팅", status["summary"])              # the host asks for one; whether to is not a run's to say
        self.assertNotIn("업데이트", status["summary"])

    def observation(self, cuda):
        with mock.patch.object(CH, "probe_host", return_value=self.probe(cuda=cuda)):
            return CH._run_gpu_observation("gpu", {"ssh_host": "local"})

    @staticmethod
    def cards(*used):
        """CUDA's order is the cards' PCI order; the fixture's device minors run the other way."""
        return [{"index": index, "uuid": "GPU-%d" % (1 - index), "total": 48508, "used": mib} for index, mib in enumerate(used)]

    def test_a_run_starts_on_a_free_card_whose_memory_was_read(self):
        for pid in (71, 72, 73):
            (self.root / ("proc/%d/stat" % pid)).unlink()
        seen = self.observation(self.cards(18, 20))
        self.assertEqual([(g["index"], g["uuid"], g["free_mib"]) for g in seen["gpus"]], [(0, "GPU-1", 48490), (1, "GPU-0", 48488)])
        self.assertEqual(seen["suggested_gpu"], 0)
        self.assertEqual([gpu_leases.select(seen, [], asked) for asked in (None, "1")], [["0"], ["1"]])
        reserved = [{"gpus": ["0"], "owner": None, "task": "train", "run_id": "", "started_at": 1}]
        self.assertEqual(gpu_leases.select(seen, reserved, None), ["1"])

    def test_a_card_in_use_is_refused_by_its_memory_or_its_process(self):
        # Another account holds the first card: no process of it is visible, only its memory. The second has this account's run.
        (self.root / "proc/72/stat").unlink()
        seen = self.observation(self.cards(21000, 30))
        self.assertIsNone(seen["suggested_gpu"])
        with self.assertRaisesRegex(gpu_leases.GPUUnavailable, "gpu0: 21000 MiB in use; gpu1: .*free GPUs: none"):
            gpu_leases.select(seen, [], None)

    def test_cards_that_do_not_all_answer_stay_unknown(self):
        for cuda in ([], self.cards(18), self.cards(18, None), [{**row, "uuid": "GPU-x"} for row in self.cards(18, 20)]):
            with self.subTest(cuda=cuda):
                seen = self.observation(cuda)
                self.assertEqual(seen["gpu_status"]["memory"], "unread")
                self.assertTrue(all(g["free_mib"] is None for g in seen["gpus"]))
                with self.assertRaises(gpu_leases.GPUUnavailable):
                    gpu_leases.select(seen, [], None, share=True)

    def test_unknown_error_does_not_invent_a_cause(self):
        status = self.probe("GPU read failed")["gpu_status"]
        self.assertNotIn("드라이버 불일치", status["summary"])
        self.assertIsNone(status["library_version"])

    def test_pid_reuse_environment_race_and_foreign_euid_supply_no_work(self):
        stable = {"ppid": 0, "pgid": 71, "start": 99, "state": "S"}
        calls = {}

        def reused(pid):
            calls[pid] = calls.get(pid, 0) + 1
            return {**stable, "start": 99 if calls[pid] == 1 else 100}

        changes = iter(range(1000))
        for overrides in ({"proc_stat": reused}, {"same_euid": lambda pid: False},
                          {"identity_env": lambda pid: {"CUDA_VISIBLE_DEVICES": str(next(changes))}}):
            with self.subTest(overrides=list(overrides)):
                host = self.probe(overrides=overrides)
                self.assertTrue(all(not g["processes"] for g in host["gpus"]))

    def test_uuid_mask_and_unknown_mask_keep_placement_evidence_distinct(self):
        self.write("proc/71/environ", "HEARTING_COMPUTE_RUN_ID=fix\0CUDA_VISIBLE_DEVICES=GPU-0\0")
        self.write("proc/73/environ", "HEARTING_COMPUTE_RUN_ID=fix\0CUDA_VISIBLE_DEVICES=GPU-0\0")
        host = self.probe()
        self.assertEqual([p["pid"] for p in host["gpus"][0]["processes"]], [71])
        self.assertEqual([p["pid"] for p in host["gpus"][1]["processes"]], [72])
        self.write("proc/71/environ", "HEARTING_COMPUTE_RUN_ID=fix\0CUDA_VISIBLE_DEVICES=unresolved\0")
        self.write("proc/73/environ", "HEARTING_COMPUTE_RUN_ID=fix\0CUDA_VISIBLE_DEVICES=unresolved\0")
        self.write("proc/71/maps", "")
        self.write("proc/73/maps", "")
        host = self.probe()
        self.assertEqual(host["gpu_status"]["running_count"], 1)
        accessed = next(p for p in host["gpus"][0]["processes"] if p["pid"] == 71)
        self.assertEqual(accessed["gpu_placement"], "device-access-only")
        self.assertEqual(render._gpu_state(host["gpus"][0]), "unknown")

    def test_render_and_session_lines_preserve_work_in_every_harness(self):
        host = self.probe()
        render.set_compute_hosts({"configured": True, "hosts": [host]})
        self.addCleanup(render.set_compute_hosts, None)
        with mock.patch.dict(render._ROUTE_FOLD, {render._GPU_FOLD_ALL: False}, clear=True):
            for width in (60, 100, 168):
                rows = render._compute_host_rows(width)
                text = "\n".join(render._plain(row) for row in rows)
                self.assertIn('GPU status unreadable', text)
                self.assertIn("runs:2", text)
                self.assertIn("unknown", text)
                self.assertIn("fix.yaml", text)
                self.assertIn("varying.yaml", text)
                self.assertNotIn("Failed to initialize", text)
                self.assertTrue(all(render._dw(render._plain(row)) <= width for row in rows))
            for harness in ("claude", "codex", "opencode"):
                for gpu in host["gpus"]:
                    gpu["processes"][0]["session_owner"]["harness"] = harness
                resources = render._gpu_session_resources({"hosts": [host]})
                self.assertEqual([r["index"] for r in resources[harness, "sid-exact"]], [0, 1])
                self.assertIn("unknown", "\n".join(render._plain(r) for r in render._gpu_resource_strip(resources[harness, "sid-exact"], 168)))

    def test_reloaded_frame_yields_to_new_or_expired_gpu_observations(self):
        names = ("_RELOAD_FRAME", "_RELOAD_FRAME_AT", "_RELOAD_FRAME_COMPUTE_AT",
                 "_COMPUTE_HOSTS", "_COMPUTE_HOSTS_SET_AT", "_OFFSET", "_SELECT_MODE",
                 "_RESUME_ORDER", "_ROUTE_FOLD", "_CURSOR_ID")
        saved = {name: getattr(render, name, None) for name in names}
        self.addCleanup(lambda: [setattr(render, name, value) for name, value in saved.items()])
        host = self.probe()
        screen = mock.Mock()
        screen.getmaxyx.return_value = 100, 168
        render._SELECT_MODE = False
        render._ROUTE_FOLD = {render._GPU_FOLD_ALL: False}
        with mock.patch.object(render.time, "monotonic", return_value=0):
            render.set_compute_hosts({"configured": True, "hosts": [host]})
            rows = render._compute_host_rows(168)
            owned = render._gpu_session_resources()["claude", "sid-exact"]
            rows += render._gpu_resource_strip(owned, 168)
            with mock.patch.object(render, "_build_lines", return_value=rows), \
                    mock.patch.object(render, "_addline"), mock.patch.object(render.curses, "doupdate"):
                render._draw(screen, [], [], "both", 0)
            handoff = json.loads(json.dumps(render.viewer_state(render._LiveOrderState())))
        for age, replacement, expect_old in ((1, False, True), (1, True, False), (31, False, False)):
            with self.subTest(age=age, replacement=replacement), \
                    mock.patch.object(render.time, "monotonic", return_value=age):
                render.reset_scroll()
                render.set_compute_hosts(None)  # new interpreter starts without a GPU sample
                render.restore_viewer_state(handoff)
                if replacement:
                    render.set_compute_hosts({"configured": True, "hosts": []})
                with mock.patch.object(render, "_addline") as draw, \
                        mock.patch.object(render.curses, "doupdate"):
                    render._draw(screen, [], [], "both", 0, loading=True)
                text = "\n".join(render._plain(call.args[2]) for call in draw.call_args_list)
                self.assertEqual("fix.yaml" in text, expect_old)
                self.assertEqual("varying.yaml" in text, expect_old)
                self.assertEqual("runs:2" in text, expect_old)
        entries = compute_hosts.unregistered_gpu({"configured": True, "hosts": [host]})
        self.assertEqual(len(entries), 2)

    def test_fleet_preserves_valid_fallback_after_slow_probe_preparation(self):
        host = self.probe()
        tool = self.root / "slow_probe.py"
        tool.write_text("import json,time\ntime.sleep(5.2)\nprint(json.dumps(%r))\n" %
                        {"hosts": [host]})
        config = self.root / "compute-hosts.yaml"
        config.write_text("schema_version: 1\n")
        with mock.patch.dict(os.environ, {"COMPUTE_HOSTS_CONFIG": str(config),
                                          "FLEET_COMPUTE_HOSTS_TOOL": str(tool)}):
            snapshot = compute_hosts.collect()
        self.assertNotIn("error", snapshot)
        self.assertEqual(snapshot["hosts"][0]["gpu_status"]["running_count"], 2)
        self.assertEqual([g["index"] for g in snapshot["hosts"][0]["gpus"]], [0, 1])

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})
    def test_admission_refuses_unknown_measurement_even_with_share(self):
        host = self.probe()
        with mock.patch.object(CH, "probe_host", return_value=host):
            observation = CH._run_gpu_observation("gpu", {"ssh_host": "local"})
        self.assertEqual(observation["gpu_status"], host["gpu_status"])
        for requested in (None, "0", "1"):
            for share in (False, True):
                with self.assertRaisesRegex(gpu_leases.GPUUnavailable, "GPU 상태 확인 불가.*실행 중 2개"):
                    gpu_leases.select(observation, [], requested=requested, share=share)
        self.assertEqual(gpu_leases.select(host, [], requested=""), [])

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})
    def test_probe_human_output_uses_summary_and_keeps_raw_error_in_json(self):
        host = self.probe()
        from types import SimpleNamespace
        config = {"hosts": {"gpu": {"ssh_host": "local"}}, "run_root": self.root}
        for as_json in (True, False):
            output, warning = io.StringIO(), io.StringIO()
            with mock.patch.object(CH, "load_config", return_value=config), \
                    mock.patch.object(CH, "_probe_selected", return_value=[host]), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(warning):
                self.assertEqual(CH.cmd_probe(SimpleNamespace(hosts=["gpu"], json=as_json)), 0)
            self.assertNotIn("Failed to initialize", warning.getvalue())
            if as_json:
                self.assertIn("Failed to initialize", json.loads(output.getvalue())[0]["detail"])
                self.assertIn("GPU 상태 확인 불가", warning.getvalue())
            else:
                self.assertIn("GPU 상태 확인 불가", output.getvalue())
                self.assertIn("모름", output.getvalue())
                self.assertIn("fix.yaml", output.getvalue())

    def test_status_line_reads_in_the_declared_language_and_the_payload_stays(self):
        for error in (None, "GPU read failed"):
            status = (self.probe(error) if error else self.probe())["gpu_status"]
            with self.subTest(error=error):
                with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"}):
                    self.assertTrue(gpu_leases.gpu_status_text(status).startswith("GPU 상태 확인 불가"))
                with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}):
                    english = gpu_leases.gpu_status_text(status)
                self.assertTrue(english.startswith("GPU status unreadable"), english)
                self.assertTrue(english.endswith(" · runs on the GPU: 2"), english)
                self.assertNotIn("reboot", english)
                self.assertTrue(status["summary"].startswith("GPU 상태 확인 불가"))
        host = self.probe()
        self.assertIn(" · driver mismatch (library 580.178 / module 580.173.02)",
                      self._english(gpu_leases.gpu_status_text, host["gpu_status"]))
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}):
            with self.assertRaisesRegex(gpu_leases.GPUUnavailable,
                                        r"^GPU status unreadable.* · runs on the GPU: 2 · devices in use: GPU 0, GPU 1"
                                        r" · cannot reserve a GPU for a new run$"):
                gpu_leases.select(host, [], requested=None)

    def test_admission_still_refuses_without_a_readable_catalog(self):
        host = self.probe()
        with mock.patch("importlib.util.spec_from_file_location", side_effect=FileNotFoundError("gone")):
            with self.assertRaisesRegex(gpu_leases.GPUUnavailable, "gpu unavailable"):
                gpu_leases.select(host, [], requested=None)

    @staticmethod
    def _english(function, *args):
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}):
            return function(*args)

    def test_empty_query_error_cannot_allow_share_on_an_unmeasured_gpu(self):
        host = self.probe("  \n")
        self.assertTrue(host["detail"])
        for row in (host, {**host, "detail": ""}, {**host, "detail": "", "gpu_status": None}):
            with self.assertRaises(gpu_leases.GPUUnavailable):
                gpu_leases.select(row, [], share=True)

    @mock.patch.dict("os.environ", {"FLEET_NOW_LANG": "Korean"})   # Korean screen words
    def test_failed_nvml_reaches_real_reservation_snapshot_without_writing(self):
        namespace = self.root / "proc/self/ns/pid"
        namespace.parent.mkdir(parents=True)
        namespace.symlink_to("pid:[fixture]")
        state = self.root / "gpu-leases.json"
        state.write_text(json.dumps({"schema_version": 1, "leases": {"lease": {
            "host": socket.gethostname().lower().split(".")[0], "pid": 71,
            "starttime": "99", "pid_namespace": "pid:[fixture]", "gpus": ["0"],
            "owner": {"label": "확인된 예약"}, "task": "train", "started_at": 10,
        }}}))
        original, mtime = state.read_bytes(), state.stat().st_mtime_ns
        with mock.patch.object(gpu_leases, "state_path", return_value=state), \
                mock.patch.object(CH, "remote", return_value=subprocess.CompletedProcess([], 0, '{"gpus":[]}', "")) as remote:
            CH.probe_host("gpu", {"ssh_host": "local"}, ssh_session_bridges=[])
        # Execute the actual composed script, including its embedded lease API.
        script = remote.call_args.kwargs["input"]
        # The cards' addresses run against their minors: the lease's GPU 0, as nvidia-smi numbers it, is minor 1.
        cards = [self.root / ("proc/driver/nvidia/gpus/0000:%02x:00.0/information" % minor) for minor in (0, 1)]
        for card, bus in zip(cards, ("81", "01")):
            card.write_text(card.read_text() + "Bus Location: 0000:%s:00.0\n" % bus)
        host = self.probe(script=script)
        self.assertEqual([([p["pid"] for p in g["processes"]], len(g["reservations"])) for g in host["gpus"]], [([72], 1), ([71], 0)])
        self.assertEqual(host["unplaced_gpu_reservations"], [])
        # An address that is not known leaves only the minors, which place no reservation.
        cards[0].write_text(cards[0].read_text().replace("0000:81:00.0", "unknown"))
        host = self.probe(script=script)
        self.assertEqual([[p["pid"] for p in g["processes"]] for g in host["gpus"]], [[71], [72]])
        self.assertTrue(all(not g["reservations"] for g in host["gpus"]))
        self.assertEqual(host["unplaced_gpu_reservations"][0]["owner"]["label"], "확인된 예약")
        render.set_compute_hosts({"configured": True, "hosts": [host]})
        self.addCleanup(render.set_compute_hosts, None)
        text = "\n".join(render._plain(r) for r in render._compute_host_rows(168))
        # A stored label without an exact session identity is not an occupant name.
        self.assertIn("GPU reserved · device unknown · 미귀속", text)
        self.assertNotIn("확인된 예약", text)
        self.assertEqual(host["gpu_status"]["running_count"], 2)
        self.assertEqual(state.read_bytes(), original)
        self.assertEqual(state.stat().st_mtime_ns, mtime)
        self.assertFalse(Path(str(state) + ".lock").exists())

    def test_invalid_cuda_identifier_stops_mask_and_uuid_prefix_is_host_unique(self):
        for pid in (71, 73):
            self.write("proc/%d/environ" % pid,
                       "HEARTING_COMPUTE_RUN_ID=fix\0CUDA_DEVICE_ORDER=PCI_BUS_ID\0CUDA_VISIBLE_DEVICES=0,-1,1\0")
            self.write("proc/%d/maps" % pid, "")
        host = self.probe()
        self.assertEqual([p["pid"] for p in host["gpus"][0]["processes"]], [71])
        self.assertEqual([p["pid"] for p in host["gpus"][1]["processes"]], [72])
        self.process(75, "ambiguous-uuid", "GPU-", devices=(0,))
        host = self.probe()
        process = next(p for p in host["gpus"][0]["processes"] if p["pid"] == 75)
        self.assertEqual(process["gpu_placement"], "device-access-only")
        self.assertEqual(host["gpu_status"]["running_count"], 2)

    def test_numeric_cuda_ordinal_is_not_assumed_to_be_device_minor(self):
        self.process(75, "order", "0", mapped=())
        host = self.probe()
        for gpu in host["gpus"]:
            process = next(p for p in gpu["processes"] if p["pid"] == 75)
            self.assertEqual(process["gpu_placement"], "device-access-only")
        # CUDA PCI ordinal 0 is physical minor 1 on this fixture host.
        for index, bus in ((0, "0000:90:00.0"), (1, "0000:10:00.0")):
            self.write("proc/driver/nvidia/gpus/0000:%02x:00.0/information" % index,
                       "GPU UUID: GPU-%d\nDevice Minor: %d\nBus Location: %s\n" % (index, index, bus))
        self.write("proc/75/environ", "HEARTING_COMPUTE_RUN_ID=order\0CUDA_DEVICE_ORDER=PCI_BUS_ID\0CUDA_VISIBLE_DEVICES=0\0")
        host = self.probe()
        self.assertEqual([(g["index"], g["uuid"]) for g in host["gpus"]], [(0, "GPU-1"), (1, "GPU-0")])    # as nvidia-smi numbers them
        self.assertNotIn(75, [p["pid"] for p in host["gpus"][1]["processes"]])
        process = next(p for p in host["gpus"][0]["processes"] if p["pid"] == 75)
        self.assertEqual(process["gpu_placement"], "visible-device-access")
        self.write("proc/75/maps", "100-200 rw-s 0 00:00 0 /dev/nvidia0\n")
        host = self.probe()
        process = next(p for p in host["gpus"][1]["processes"] if p["pid"] == 75)
        self.assertEqual((process["gpu_placement"], process["mapped_gpu_indexes"]), ("mapped-device-access", [1]))


if __name__ == "__main__":
    unittest.main()
