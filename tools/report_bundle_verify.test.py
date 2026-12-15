#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import base64
import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import wave

HERE = Path(__file__).resolve().parent
CLEAN_ENV = {k: v for k, v in os.environ.items() if not k.startswith((
    "AGENT_DISPATCH_", "AGENT_ROUTE_", "AGENT_REVIEW_", "AGENT_ARTIFACT_"))}
SPEC = importlib.util.spec_from_file_location("bundle", HERE / "report-bundle.py")
B = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(B)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def corrupt_ogg_audio_pages(path):
    payload = bytearray(path.read_bytes()); offset = 0; audio_serial = None; pages = []
    while offset + 27 <= len(payload) and payload[offset:offset + 4] == b"OggS":
        segments = payload[offset + 26]; table_end = offset + 27 + segments
        size = sum(payload[offset + 27:table_end]); page_end = table_end + size
        serial = int.from_bytes(payload[offset + 14:offset + 18], "little")
        body = bytes(payload[table_end:page_end]); pages.append((offset, serial, table_end, page_end, body))
        if body.startswith(b"\x01vorbis"): audio_serial = serial
        offset = page_end
    if audio_serial is None: raise AssertionError("fixture has no Vorbis stream")
    changed = 0
    for page, serial, start, end, body in pages:
        setup = body.find(b"\x05vorbis")
        if serial != audio_serial or setup < 0:
            continue
        # Keep the container readable so FFmpeg reaches the damaged audio
        # setup instead of silently dropping a page with a bad checksum.
        payload[start + setup + 7:end] = bytes(end - start - setup - 7)
        payload[page + 22:page + 26] = bytes(4)
        checksum = 0
        for value in payload[page:end]:
            checksum ^= value << 24
            for _ in range(8):
                checksum = ((checksum << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if checksum & 0x80000000 else (checksum << 1) & 0xFFFFFFFF
        payload[page + 22:page + 26] = checksum.to_bytes(4, "little")
        changed += 1
    if not changed: raise AssertionError("fixture has no Vorbis setup page")
    path.write_bytes(payload)


class BundleV2Tests(unittest.TestCase):
    def test_report_status_and_read_are_read_only_display_entrypoints(self):
        payload = {
            "verification": {"verdict": "PASS", "peers": [], "history": []},
            "completion": {"state": "complete"},
            "required_input_observation": {"state": "confirmed", "reasons": []},
            "display": {"verification_label": "검증 통과", "completion_label": "작업 완료",
                        "required_input_label": "필수 입력 확인", "limitations": [],
                        "entrypoints": [{"label": "보고서 HTML", "href": "file:///report/index.html"}]},
            "entrypoints": [{"label": "보고서 HTML", "path": "index.html",
                             "href": "file:///report/index.html"}],
        }
        source = "/tmp/report-source"
        with mock.patch.object(B.REPORT_PROJECTION, "project_report", return_value=payload) as project, \
                mock.patch("webbrowser.open") as browser:
            for command in ("status", "read"):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(B.main([command, "--source", source, "--json"]), 0)
                self.assertEqual(json.loads(output.getvalue()), payload)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(B.main(["read", "--source", source, "--format", "html"]), 0)
            self.assertIn("검증 통과", output.getvalue())
            self.assertIn("file:///report/index.html", output.getvalue())
            self.assertNotIn("<script", output.getvalue().lower())
            self.assertEqual(project.call_count, 3)
            browser.assert_not_called()
            with self.assertRaisesRegex(B.BundleError, "cannot be combined"):
                B.main(["read", "--source", source, "--json", "--format", "html"])

    def test_routed_status_uses_declared_report_subtree_when_source_is_omitted(self):
        import artifact_context
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); cycle=root/"cycle"; output=cycle/"artifacts"
            node={"id":"report","outputs":["report/REPORT.md","report/index.html",
                "report/report_manifest.json","experiment-artifact"],
                "write_scope":["report/REPORT.md","report/index.html","report/report_manifest.json"]}
            context=artifact_context.ArtifactContext(root,{"route_id":"rt-report"},node,"report",
                None,cycle,output,root,"route-lineage")
            projected={"status":"current"}
            with mock.patch("artifact_context.resolve_context",return_value=context), \
                 mock.patch.object(B.REPORT_PROJECTION,"project_report",return_value=projected) as project, \
                 mock.patch("sys.stdout",new_callable=io.StringIO) as stdout:
                self.assertEqual(B.main(["status","--json"]),0)
            self.assertEqual(project.call_args.args[0],str(output/"report"))
            self.assertEqual(json.loads(stdout.getvalue()),projected)

    def test_routed_bundle_and_manifest_verifier_default_to_current_report(self):
        import importlib.util
        fixture_spec=importlib.util.spec_from_file_location(
            "artifact_producer_fixture_for_report_context",HERE.parent/"utilities"/"artifact_producer.test.py")
        fixture_module=importlib.util.module_from_spec(fixture_spec); fixture_spec.loader.exec_module(fixture_module)
        fixture=fixture_module.ProducerTestBase("runTest"); fixture.setUp()
        runtime_home=fixture._env.get("AGENT_HOME") or str(HERE.parent)
        inherited={key:value for key,value in os.environ.items() if key.startswith((
            "AGENT_DISPATCH_","AGENT_ROUTE_","AGENT_REVIEW_","AGENT_ARTIFACT_"))}
        for key in inherited: os.environ.pop(key,None)
        try:
            os.environ["AGENT_HOME"]=runtime_home
            source=Path(fixture._tmp.name)/"source"; source.mkdir()
            subprocess.run(["git","init","-q",str(source)],check=True)
            subprocess.run(["git","-C",str(source),"config","user.email","fixture@example.invalid"],check=True)
            subprocess.run(["git","-C",str(source),"config","user.name","Fixture"],check=True)
            (source/"README").write_text("source\n")
            subprocess.run(["git","-C",str(source),"add","."],check=True)
            subprocess.run(["git","-C",str(source),"commit","-qm","source"],check=True)
            fixture.activate()
            dispatch=fixture_module.dispatch_evidence()
            for row in dispatch["tuples"]: row["checked_worktree"]=str(source)
            route=fixture_module.R.compile_route("autopilot-lab","eval","standard",cwd=source,
                artifact_root=fixture.root,predicates=[],transport="headless",tracking="tracked",
                tracked_gate_evidence=fixture_module.gate_evidence(),dispatch_evidence=dispatch,slug="report-cli")
            route_file=Path(fixture_module.L.admit_runtime_route(fixture.root,route).route_file)
            begun=fixture_module.P.begin(fixture.root,route_file=route_file,capability="autopilot-lab",
                intensity="standard",require_cycle=True)
            node=next(row for row in route["nodes"] if row.get("id")=="report")
            report=Path(begun["cycle_dir"])/"artifacts/report"; report.mkdir(parents=True)
            manifest,_data=self.prose(report)
            env={key:value for key,value in os.environ.items() if not key.startswith((
                "AGENT_DISPATCH_","AGENT_ROUTE_","AGENT_REVIEW_","AGENT_ARTIFACT_"))}
            env={**env,"AGENT_HOME":runtime_home,"AGENT_DISPATCH_JOBS":str(fixture.jobs),
                "AGENT_ARTIFACT_ROOT":str(fixture.root),"AGENT_ROUTE_FILE":str(route_file),
                "AGENT_ROUTE_ID":route["route_id"],"AGENT_ROUTE_NODE":node["id"],
                "AGENT_DISPATCH_WORKTREE":str(source),**begun["env"]}
            status=subprocess.run([sys.executable,str(HERE/"report-bundle.py"),"status","--json"],
                cwd=source,env=env,text=True,capture_output=True)
            self.assertEqual(status.returncode,0,status.stdout+status.stderr)
            self.assertTrue(json.loads(status.stdout))
            verify=subprocess.run([sys.executable,str(HERE/"report-manifest-verify.py"),"--classification"],
                cwd=source,env=env,text=True,capture_output=True)
            self.assertEqual(verify.returncode,0,verify.stdout+verify.stderr)
            self.assertEqual(verify.stdout.strip(),"bundle/v2")
            standalone=subprocess.run([sys.executable,str(HERE/"report-bundle.py"),"status"],
                cwd=source,env=CLEAN_ENV,text=True,capture_output=True)
            self.assertEqual(standalone.returncode,2,standalone.stderr)
        finally:
            fixture.doCleanups()
            for key in tuple(os.environ):
                if key.startswith(("AGENT_DISPATCH_","AGENT_ROUTE_","AGENT_REVIEW_","AGENT_ARTIFACT_")):
                    os.environ.pop(key,None)
            os.environ.update(inherited)

    def test_cross_repo_v2_golden_shapes_are_exact(self):
        link = json.loads((HERE.parent / "capabilities/report-bundle-link-existing.request.example.json").read_text())
        receipt = json.loads((HERE.parent / "capabilities/report-bundle-receipt.v2.example.json").read_text())
        self.assertEqual(set(link), {"schema_version", "bundle_id", "version", "entrypoint", "mode", "documents"})
        self.assertEqual(set(link["documents"][0]), {"document_id", "note_id"})
        self.assertEqual(set(receipt), {"schema_version", "event", "status", "completed_at", "bundle_id", "version", "entrypoint"})
        for value in (link, receipt):
            encoded = json.dumps(value)
            for forbidden in ("source_path", "source_capability", "project_root", "body"):
                self.assertNotIn(forbidden, encoded)

    def prose(self, root, project="proj", experiment="exp", version="v1"):
        (root / "media").mkdir()
        (root / "REPORT.md").write_text("# Report\n[Open report](index.html)\n", encoding="utf-8")
        (root / "index.html").write_text('<h1>Report</h1><a href="REPORT.md">source</a>', encoding="utf-8")
        files = [{"path": name, "sha256": digest(root / name)} for name in ("REPORT.md", "index.html")]
        data = {"schema_version": 2, "bundle_id": project + "/" + experiment, "project": project,
                "experiment_id": experiment, "version": version, "entrypoint": "index.html",
                "files": files, "media": []}
        path = root / "report_manifest.json"; path.write_text(json.dumps(data), encoding="utf-8")
        return path, data

    def add_media(self, root, data):
        media = root / "media"
        with wave.open(str(media / "audio.wav"), "wb") as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(8000); wav.writeframes(struct.pack("<h", 0) * 80)
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        (media / "waveform.png").write_bytes(png)
        (media / "spectrogram.png").write_bytes(png)
        (media / "playback.html").write_text(
            '<audio controls src="audio.wav"></audio><img src="waveform.png"><img src="spectrogram.png">',
            encoding="utf-8",
        )
        kinds = ("audio", "waveform", "spectrogram", "playback")
        names = ("audio.wav", "waveform.png", "spectrogram.png", "playback.html")
        for name, kind in zip(names, kinds):
            row = {"path": "media/" + name, "sha256": digest(media / name)}
            data["files"].append(dict(row)); data["media"].append(dict(row, sample_id="s1", kind=kind))

    def replace_audio(self, root, data, replacement):
        audio = next(row for row in data["media"] if row["kind"] == "audio")
        file_row = next(row for row in data["files"] if row["path"] == audio["path"])
        old = root / audio["path"]
        if old != replacement and old.exists(): old.unlink()
        new_path = replacement.relative_to(root).as_posix(); new_hash = digest(replacement)
        old_name = Path(audio["path"]).name
        audio.update(path=new_path, sha256=new_hash); file_row.update(path=new_path, sha256=new_hash)
        playback = root / "media/playback.html"
        playback.write_text(playback.read_text().replace(old_name, replacement.name), encoding="utf-8")
        playback_hash = digest(playback)
        next(row for row in data["files"] if row["path"] == "media/playback.html")["sha256"] = playback_hash
        next(row for row in data["media"] if row["kind"] == "playback")["sha256"] = playback_hash

    def test_prose_only_passes(self):
        with tempfile.TemporaryDirectory() as td:
            result = B.VERIFY.verify(self.prose(Path(td))[0])
            self.assertEqual(result["bundle_classification"], "bundle/v2")
            self.assertEqual(result["samples"], 0)

    def test_root_escape_missing_hash_and_unlisted_fail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root)
            (root / "index.html").write_text('<a href="../escape">x</a>', encoding="utf-8")
            data["files"][1]["sha256"] = digest(root / "index.html"); path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "escapes root"): B.VERIFY.verify(path)
            (root / "index.html").write_text('<a href="missing.md">x</a>', encoding="utf-8")
            data["files"][1]["sha256"] = digest(root / "index.html"); path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "missing internal"): B.VERIFY.verify(path)
            (root / "index.html").write_text("ok", encoding="utf-8"); path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "hash mismatch"): B.VERIFY.verify(path)
            data["files"][1]["sha256"] = digest(root / "index.html"); (root / "extra.txt").write_text("x"); path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "inventory mismatch"): B.VERIFY.verify(path)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg actual-decode fixture")
    def test_declared_media_must_actually_decode_and_dom_bind_one_to_one(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root)
            media = root / "media"; self.add_media(root, data)
            path.write_text(json.dumps(data)); self.assertEqual(B.VERIFY.verify(path)["media"], 4)
            (media / "waveform.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            data["files"][3]["sha256"] = digest(media / "waveform.png"); data["media"][1]["sha256"] = data["files"][3]["sha256"]; path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "decode failed"): B.VERIFY.verify(path)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg actual-decode fixture")
    def test_playback_comments_do_not_count_as_dom_bindings(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root); self.add_media(root, data)
            playback = root / "media/playback.html"
            playback.write_text("<!-- audio.wav waveform.png spectrogram.png -->", encoding="utf-8")
            data["files"][-1]["sha256"] = digest(playback); data["media"][-1]["sha256"] = digest(playback)
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "does not bind"): B.VERIFY.verify(path)

    def test_declared_media_fails_closed_when_ffmpeg_is_missing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root); self.add_media(root, data); path.write_text(json.dumps(data))
            with mock.patch.object(B.VERIFY.shutil, "which", return_value=None):
                with self.assertRaisesRegex(ValueError, "ffmpeg unavailable"): B.VERIFY.verify(path)

    def test_ffmpeg_decode_invocation_is_shell_free_bounded_and_output_free(self):
        completed = mock.Mock(returncode=0)
        with mock.patch.object(B.VERIFY.shutil, "which", return_value="/usr/bin/ffmpeg"), mock.patch.object(
            B.VERIFY.subprocess, "run", return_value=completed,
        ) as run:
            B.VERIFY._decode_media(Path("/fixture/audio.wav"), "audio")
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertIn("0:a:0", run.call_args.args[0]); self.assertIn("-vn", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["timeout"], 10)
        self.assertIs(run.call_args.kwargs["stdout"], B.VERIFY.subprocess.DEVNULL)
        self.assertIs(run.call_args.kwargs["stderr"], B.VERIFY.subprocess.DEVNULL)

    def test_reference_srcset_style_and_inventory_links_are_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root)
            cases = (
                (root / "REPORT.md", "[outside][escape]\n\n[escape]: ../outside.md\n", "escapes root"),
                (root / "index.html", '<img srcset="REPORT.md 1x, ../outside.png 2x">', "escapes root"),
                (root / "index.html", "<style>body{background:url('../outside.png')}</style>", "escapes root"),
                (root / "index.html", "<style>@import '../outside.css';</style>", "escapes root"),
                (root / "index.html", '<a href="report_manifest.json">manifest</a>', "not in bundle inventory"),
                (root / "index.html", '<link rel="stylesheet" href="https://evil.invalid/x.css">', "non-self-contained resource"),
                (root / "index.html", '<img src="data:image/png;base64,AAAA">', "non-self-contained resource"),
                (root / "index.html", '<video poster="data:image/png;base64,AAAA"></video>', "non-self-contained resource"),
                (root / "index.html", '<img srcset="data:image/png;base64,AAAA 1x">', "non-self-contained resource"),
                (root / "index.html", '<style>body{background:url(data:image/png;base64,AAAA)}</style>', "non-self-contained resource"),
                (root / "index.html", '<style>@import "data:text/css,body{}";</style>', "non-self-contained resource"),
                (root / "REPORT.md", '![pixel](data:image/png;base64,AAAA)', "non-self-contained resource"),
            )
            for target, text, error in cases:
                (root / "REPORT.md").write_text("# Report\n[Open report](index.html)\n", encoding="utf-8")
                (root / "index.html").write_text('<h1>Report</h1><a href="REPORT.md">source</a>', encoding="utf-8")
                target.write_text(text, encoding="utf-8")
                for row in data["files"]: row["sha256"] = digest(root / row["path"])
                path.write_text(json.dumps(data))
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, error): B.VERIFY.verify(path)

    def test_active_html_and_svg_content_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root)
            cases = (
                "<script>location='x'</script>",
                '<img src="REPORT.md" onerror="alert(1)">',
                '<a href="javascript:alert(1)">x</a>',
                '<meta http-equiv="refresh" content="0; url=REPORT.md">',
                '<iframe srcdoc="<p>x</p>"></iframe>',
                '<base href="https://example.invalid/"><a href="REPORT.md">x</a>',
                '<form action="https://example.invalid/"><button>send</button></form>',
            )
            for html in cases:
                (root / "index.html").write_text(html, encoding="utf-8")
                data["files"][1]["sha256"] = digest(root / "index.html")
                path.write_text(json.dumps(data))
                with self.subTest(html=html), self.assertRaisesRegex(ValueError, "active HTML content forbidden"):
                    B.VERIFY.verify(path)
            svg = root / "diagram.svg"; svg.write_text('<svg onload="alert(1)"></svg>', encoding="utf-8")
            data["files"].append({"path": svg.name, "sha256": digest(svg)})
            (root / "index.html").write_text('<img src="diagram.svg">', encoding="utf-8")
            data["files"][1]["sha256"] = digest(root / "index.html"); path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "active HTML content forbidden"): B.VERIFY.verify(path)

    def test_markdown_raw_html_resources_and_active_content_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root)
            cases = (
                ('<img src="https://evil.invalid/x.png">', "non-self-contained resource"),
                ("<script>alert(1)</script>", "active HTML content forbidden"),
                ('<img src="index.html" onerror="alert(1)">', "active HTML content forbidden"),
                ('<a href="javascript:alert(1)">x</a>', "active HTML content forbidden"),
                ('<meta http-equiv="refresh" content="0; url=index.html">', "active HTML content forbidden"),
                ('<link rel="stylesheet" href="https://evil.invalid/x.css">', "non-self-contained resource"),
                ('<div formaction="https://evil.invalid/">x</div>', "active HTML content forbidden"),
                ('<img src="data:image/png;base64,AAAA">', "non-self-contained resource"),
            )
            for markdown, error in cases:
                (root / "REPORT.md").write_text(markdown, encoding="utf-8")
                data["files"][0]["sha256"] = digest(root / "REPORT.md"); path.write_text(json.dumps(data))
                with self.subTest(markdown=markdown), self.assertRaisesRegex(ValueError, error): B.VERIFY.verify(path)
            (root / "REPORT.md").write_text("ordinary data:image/png;base64,AAAA text and `![pixel](data:image/png;base64,AAAA)` code\n```html\n<script>example</script>\n![pixel](data:image/png;base64,AAAA)\n```\n[report](index.html)\n", encoding="utf-8")
            data["files"][0]["sha256"] = digest(root / "REPORT.md"); path.write_text(json.dumps(data))
            self.assertEqual(B.VERIFY.verify(path)["bundle_classification"], "bundle/v2")

    def test_svg_resource_href_is_not_remote_navigation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root)
            svg = root / "diagram.svg"
            for attribute in ("href", "xlink:href"):
                for target in ("https://evil.invalid/x.svg#id", "data:image/svg+xml,%3Csvg/%3E"):
                    svg.write_text('<svg><use %s="%s"></use></svg>' % (attribute, target), encoding="utf-8")
                    if not any(row["path"] == "diagram.svg" for row in data["files"]): data["files"].append({"path": "diagram.svg", "sha256": digest(svg)})
                    else: next(row for row in data["files"] if row["path"] == "diagram.svg")["sha256"] = digest(svg)
                    path.write_text(json.dumps(data))
                    with self.subTest(attribute=attribute, target=target), self.assertRaisesRegex(ValueError, "non-self-contained resource"): B.VERIFY.verify(path)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg actual-decode fixture")
    def test_audio_format_parity_wav_mp3_ogg(self):
        for suffix in (".wav", ".wave", ".mp3", ".ogg"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as td:
                root = Path(td); path, data = self.prose(root); self.add_media(root, data)
                audio = root / "media/audio.wav"
                if suffix == ".wave":
                    converted = audio.with_suffix(suffix); audio.rename(converted)
                    data["files"][2]["path"] = "media/" + converted.name
                    data["media"][0]["path"] = "media/" + converted.name
                    playback = root / "media/playback.html"
                    playback.write_text(playback.read_text().replace("audio.wav", converted.name), encoding="utf-8")
                elif suffix != ".wav":
                    converted = audio.with_suffix(suffix)
                    subprocess.run([shutil.which("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-i", str(audio), str(converted)], check=True)
                    audio.unlink(); data["files"][2]["path"] = "media/" + converted.name
                    data["media"][0]["path"] = "media/" + converted.name
                    playback = root / "media/playback.html"
                    playback.write_text(playback.read_text().replace("audio.wav", converted.name), encoding="utf-8")
                audio = root / data["media"][0]["path"]
                data["files"][2]["sha256"] = digest(audio); data["media"][0]["sha256"] = digest(audio)
                data["files"][-1]["sha256"] = digest(root / "media/playback.html")
                data["media"][-1]["sha256"] = data["files"][-1]["sha256"]
                path.write_text(json.dumps(data)); self.assertEqual(B.VERIFY.verify(path)["media"], 4)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg adversarial media fixtures")
    def test_audio_requires_real_audio_stream_and_decodes_it_when_video_is_first(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root); self.add_media(root, data)
            video_only = root / "media/audio.ogg"
            subprocess.run([
                shutil.which("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-f", "lavfi", "-i",
                "color=c=black:s=16x16:d=0.2", "-c:v", "libtheora", "-an", str(video_only),
            ], check=True)
            self.replace_audio(root, data, video_only); path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "decode failed"): B.VERIFY.verify(path)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root); self.add_media(root, data)
            mixed = root / "media/audio.ogg"
            subprocess.run([
                shutil.which("ffmpeg"), "-nostdin", "-v", "error", "-xerror",
                "-f", "lavfi", "-i", "color=c=black:s=16x16:d=0.3",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=0.3",
                "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libtheora", "-c:a", "libvorbis", "-shortest", str(mixed),
            ], check=True)
            self.replace_audio(root, data, mixed); path.write_text(json.dumps(data))
            self.assertEqual(B.VERIFY.verify(path)["media"], 4)
            corrupt_ogg_audio_pages(mixed)
            audio_hash = digest(mixed)
            next(row for row in data["files"] if row["path"] == "media/audio.ogg")["sha256"] = audio_hash
            next(row for row in data["media"] if row["kind"] == "audio")["sha256"] = audio_hash
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "decode failed"): B.VERIFY.verify(path)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg adversarial media fixtures")
    def test_images_require_allowed_magic_image_stream_and_unique_sample_kind(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root); self.add_media(root, data)
            waveform = root / "media/waveform.png"
            video = root / "media/not-image.ogg"
            subprocess.run([
                shutil.which("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-f", "lavfi", "-i",
                "color=c=black:s=16x16:d=0.2", "-c:v", "libtheora", "-an", str(video),
            ], check=True)
            waveform.write_bytes(video.read_bytes()); video.unlink()
            image_hash = digest(waveform)
            next(row for row in data["files"] if row["path"] == "media/waveform.png")["sha256"] = image_hash
            next(row for row in data["media"] if row["kind"] == "waveform")["sha256"] = image_hash
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "image format or structure invalid"): B.VERIFY.verify(path)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root); self.add_media(root, data)
            second = root / "media/audio-2.wav"; shutil.copyfile(root / "media/audio.wav", second)
            row = {"path": "media/audio-2.wav", "sha256": digest(second)}
            data["files"].append(dict(row)); data["media"].append(dict(row, sample_id="s1", kind="audio")); path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "duplicate media sample kind"): B.VERIFY.verify(path)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); _, data = self.prose(root); self.add_media(root, data)
            with mock.patch.object(B.VERIFY.shutil, "which", return_value="/usr/bin/ffmpeg"), mock.patch.object(
                B.VERIFY.subprocess, "run", return_value=mock.Mock(returncode=0),
            ) as run:
                B.VERIFY._decode_media(root / "media/waveform.png", "waveform")
            self.assertIn("0:v:0", run.call_args.args[0]); self.assertIn("-an", run.call_args.args[0])

    def test_audio_extension_and_hardlinks_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root); self.add_media(root, data)
            audio = root / "media/audio.wav"; renamed = root / "media/audio.aac"; audio.rename(renamed)
            data["files"][2]["path"] = data["media"][0]["path"] = "media/audio.aac"
            data["files"][2]["sha256"] = data["media"][0]["sha256"] = digest(renamed)
            playback = root / "media/playback.html"; playback.write_text(playback.read_text().replace("audio.wav", "audio.aac"))
            data["files"][-1]["sha256"] = data["media"][-1]["sha256"] = digest(playback); path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "WAV, MP3, or OGG"): B.VERIFY.verify(path)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root)
            os.link(root / "REPORT.md", root / "duplicate.md")
            data["files"].append({"path": "duplicate.md", "sha256": digest(root / "duplicate.md")}); path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "unsafe bundle file"): B.VERIFY.verify(path)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, _ = self.prose(root); outside = root.parent / (root.name + "-manifest-link")
            try:
                os.link(path, outside)
                with self.assertRaisesRegex(ValueError, "single-link regular file"): B.VERIFY.verify(path)
            finally:
                if outside.exists(): outside.unlink()

    def test_integrity_reason_codes_distinguish_decode_playback_and_transient(self):
        self.assertEqual(B._integrity_reason(ValueError("media decode failed: x")), "decode")
        self.assertEqual(B._integrity_reason(ValueError("playback decode failed: x")), "playback")
        self.assertEqual(B._integrity_reason(ValueError("media decode failed: ffmpeg unavailable")), "decode")
        self.assertEqual(B._integrity_reason(ValueError("bundle storage transient failure")), "transient")
        self.assertEqual(B._integrity_reason(OSError(5, "Input/output error")), "transient")

    def test_publish_is_atomic_idempotent_and_collision_safe(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td); source = base / "source"; source.mkdir(); self.prose(source)
            store = base / "store"; store.mkdir()
            result = B.publish(source, "proj", "exp", "v1", store)
            self.assertEqual(result["status"], "published")
            self.assertEqual(B.publish(source, "proj", "exp", "v1", store)["status"], "unchanged")
            (source / "REPORT.md").write_text("changed"); data=json.loads((source / "report_manifest.json").read_text()); data["files"][0]["sha256"] = digest(source / "REPORT.md"); (source / "report_manifest.json").write_text(json.dumps(data))
            with self.assertRaisesRegex(B.BundleError, "collision"): B.publish(source, "proj", "exp", "v1", store)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / "staging"; target = root / "report"
            source.mkdir(); target.mkdir()
            with self.assertRaisesRegex(B.BundleError, "collision"): B._rename_noreplace(source, target)
            self.assertTrue(source.is_dir()); self.assertTrue(target.is_dir())

    def test_deliverable_open_checks_the_published_payload_before_using_it(self):
        import deliverables
        with tempfile.TemporaryDirectory(prefix="bound-bundle-") as temporary:
            base = Path(temporary)
            root = base / ".agent_reports"
            source = root / "campaigns/fixture/report"
            source.mkdir(parents=True)
            manifest, _ = self.prose(source)
            store = base / "store"
            store.mkdir()
            publication = B.publish(source, "proj", "exp", "v1", store)
            publication["manifest_sha256"] = digest(manifest)
            identifier = "art_" + "a" * 32
            group = root / deliverables.LIST_DIR / "groups" / ("a" * 32) / "summary.json"
            item = {"id": identifier, "role": "deliverable", "unit": "folder", "path": str(source),
                    "note": "published-unverified", "version": {"kind": "unknown"}, "publication": publication}
            deliverables._write_projection(group, {"keys": ["id:" + identifier], "items": [item]})
            digest_before = digest(store / "proj/exp/v1/report/report_manifest.json")
            import artifact_entrance
            with (mock.patch.dict(os.environ, {"REPORT_BUNDLE_ROOT": str(store)}),
                  mock.patch.object(artifact_entrance, "request_refresh")):
                result = deliverables.open_target(root, identifier)
                self.assertEqual((result["location_class"], Path(result["path"])),
                                 ("bundle", store / "proj/exp/v1/report/index.html"))
                (store / "proj/exp/v1/report/index.html").write_text("<h1>Different bytes</h1>")
                self.assertEqual(digest(store / "proj/exp/v1/report/report_manifest.json"), digest_before)
                result = deliverables.open_target(root, identifier)
                self.assertEqual((result["path"], result["note"]), (str(source), "published-unverified"))
            missing = base / "another-store"
            missing.mkdir()
            with (mock.patch.dict(os.environ, {"REPORT_BUNDLE_ROOT": str(missing)}),
                  mock.patch.object(artifact_entrance, "request_refresh")):
                self.assertEqual(deliverables.open_target(root, identifier)["path"], str(source))

    def test_publish_uses_unsupported_filesystem_fallback_and_preserves_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td); source = base / "source"; source.mkdir(); self.prose(source)
            store = base / "store"; store.mkdir()
            library = mock.Mock(renameat2=mock.Mock(return_value=-1))
            with mock.patch.object(B.atomic_publish.ctypes, "CDLL", return_value=library), \
                    mock.patch.object(B.atomic_publish.ctypes, "get_errno", return_value=errno.EINVAL):
                self.assertEqual(B.publish(source, "proj", "exp", "v1", store)["status"], "published")
            target = store / "proj/exp/v1/report"
            for name in ("REPORT.md", "index.html", "report_manifest.json"):
                self.assertEqual((source / name).read_bytes(), (target / name).read_bytes())
            self.assertEqual(B.publish(source, "proj", "exp", "v1", store)["status"], "unchanged")
            self.assertEqual(B.VERIFY.verify(target / "report_manifest.json")["bundle_classification"], "bundle/v2")

    def test_integrity_sweep_writes_bundle_state_only_on_transition(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td); source = base / "source"; source.mkdir(); self.prose(source)
            store = base / "store"; store.mkdir(); B.publish(source, "proj", "exp", "v1", store)
            state = base / "monitor/state.json"; heartbeat = base / "monitor/heartbeat.json"
            first = B.run_integrity(store, state, heartbeat, checked_at="2026-08-11T00:00:00+00:00")
            self.assertEqual(first["bundle_state_writes"], 1); self.assertEqual(first["heartbeat_writes"], 1)
            state_bytes = state.read_bytes(); first_heartbeat = heartbeat.read_bytes()
            second = B.run_integrity(store, state, heartbeat, checked_at="2026-08-11T00:01:00+00:00")
            self.assertEqual(second["bundle_state_writes"], 0); self.assertEqual(state.read_bytes(), state_bytes)
            self.assertNotEqual(heartbeat.read_bytes(), first_heartbeat)
            with mock.patch.object(B.VERIFY, "verify", side_effect=OSError(5, "Input/output error")):
                transient = B.run_integrity(store, state, heartbeat, checked_at="2026-08-11T00:01:30+00:00")
            self.assertEqual(transient["bundles"]["proj/exp/v1"], {"status": "checking", "reason": "transient"})
            self.assertEqual(transient["effective_bundles"]["proj/exp/v1"], {"status": "healthy", "reason": None})
            self.assertEqual(transient["bundle_state_writes"], 0); self.assertEqual(state.read_bytes(), state_bytes)
            report = store / "proj/exp/v1/report/REPORT.md"; report.write_text("corrupt", encoding="utf-8")
            broken = B.run_integrity(store, state, heartbeat, checked_at="2026-08-11T00:02:00+00:00")
            self.assertEqual(broken["bundle_state_writes"], 1)
            self.assertEqual(broken["bundles"]["proj/exp/v1"], {"status": "broken", "reason": "hash"})
            shutil.rmtree(store / "proj/exp/v1/report")
            missing = B.run_integrity(store, state, heartbeat, checked_at="2026-08-11T00:03:00+00:00")
            self.assertEqual(missing["bundles"]["proj/exp/v1"], {"status": "broken", "reason": "missing"})
            state_bytes = state.read_bytes()
            unchanged = B.run_integrity(store, state, heartbeat, checked_at="2026-08-11T00:04:00+00:00")
            self.assertEqual(unchanged["bundle_state_writes"], 0); self.assertEqual(state.read_bytes(), state_bytes)

    def test_identity_and_version_are_explicit(self):
        with tempfile.TemporaryDirectory() as td:
            source=Path(td); self.prose(source)
            plan=B.backfill_plan(source,"proj","exp","release-7")
            self.assertEqual(plan["version"],"release-7"); self.assertFalse(plan["mutation"])
            self.assertEqual(plan["status"],"ready-v2")
            with self.assertRaisesRegex(B.BundleError,"identity"): B.publish(source,"proj","other","v1",Path(td))

    def test_generic_documents_outside_media_are_inventory_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root)
            for index in range(15):
                document = root / ("doc-%02d.md" % index)
                document.write_text("[report](REPORT.md)\n", encoding="utf-8")
                data["files"].append({"path": document.name, "sha256": digest(document)})
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(len(data["files"]), 17)
            self.assertEqual(B.VERIFY.verify(path)["bundle_classification"], "bundle/v2")

    def test_original_logs_are_hash_bound_without_manifest_shape_change(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root)
            logs = root / "logs"; logs.mkdir(); raw = logs / "eval.log"
            raw.write_text("step=1 loss=0.25\n", encoding="utf-8")
            data["files"].append({"path": "logs/eval.log", "sha256": digest(raw)})
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(set(data), B.VERIFY.V2_KEYS)
            self.assertEqual(B.VERIFY.verify(path)["bundle_classification"], "bundle/v2")
            raw.write_text("step=1 loss=0.20\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "hash mismatch"): B.VERIFY.verify(path)

    def test_manifest_byte_and_inventory_row_bounds_match_consumer(self):
        schema = json.loads((HERE.parent / "capabilities/report-bundle-manifest.schema.json").read_text())
        self.assertEqual(schema["properties"]["files"]["maxItems"], 10000)
        self.assertEqual(schema["properties"]["media"]["maxItems"], 10000)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root)
            compact = json.dumps(data, separators=(",", ":")).encode()
            path.write_bytes(compact + b" " * (B.VERIFY.MAX_MANIFEST_BYTES - len(compact)))
            self.assertEqual(path.stat().st_size, 1048576); self.assertEqual(B.VERIFY.verify(path)["bundle_classification"], "bundle/v2")
            with path.open("ab") as handle: handle.write(b" ")
            with self.assertRaisesRegex(ValueError, "1048576-byte limit"): B.VERIFY.verify(path)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path, data = self.prose(root)
            empty_hash = hashlib.sha256(b"").hexdigest()
            for index in range(9998):
                name = "f%04d" % index; (root / name).touch()
                data["files"].append({"path": name, "sha256": empty_hash})
            path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
            self.assertLessEqual(path.stat().st_size, B.VERIFY.MAX_MANIFEST_BYTES)
            self.assertEqual(len(data["files"]), 10000); self.assertEqual(B.VERIFY.verify(path)["bundle_classification"], "bundle/v2")
            data["files"].append({"path": "overflow", "sha256": empty_hash})
            path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
            self.assertLessEqual(path.stat().st_size, B.VERIFY.MAX_MANIFEST_BYTES)
            with self.assertRaisesRegex(ValueError, "2..10000"): B.VERIFY.verify(path)

    def test_backfill_maps_briefing_excludes_pipeline_summary_and_generates_index(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "00_briefing.md").write_text("brief")
            for index in range(15): (root / ("doc-%02d.md" % index)).write_text("doc")
            (root / "pipeline_summary.md").write_text("internal")
            plan = B.backfill_plan(root, "legacy", "parent", "v1")
            self.assertEqual(plan["renames"], {"00_briefing.md": "REPORT.md"})
            self.assertEqual(plan["excluded"], ["pipeline_summary.md"])
            self.assertEqual(plan["generated"], ["index.html"])
            self.assertEqual(len(plan["candidates"]["documents"]), 16)
            self.assertEqual(plan["status"], "needs-canonicalization")

    def test_authoritative_38_link_only_census_emits_ids_only_requests(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve(); bundles = []
            for index in range(38):
                source = root / ("bundle-%02d" % index); source.mkdir()
                manifest, manifest_data = self.prose(source, project="proj", experiment="exp-%02d" % index)
                documents = [{
                    "document_id": "report", "source_path": "REPORT.md",
                    "source_sha256": digest(source / "REPORT.md"), "parent_document_id": None,
                    "note_id": "note-%02d" % index, "note_body_sha256": "0" * 64,
                    "note_revision": index + 1,
                }]
                if index == 0:
                    child = source / "child.md"; child.write_text("[report](REPORT.md)\n", encoding="utf-8")
                    manifest_data["files"].append({"path": "child.md", "sha256": digest(child)})
                    manifest.write_text(json.dumps(manifest_data), encoding="utf-8")
                    documents.append({
                        "document_id": "child", "source_path": "child.md", "source_sha256": digest(child),
                        "parent_document_id": "report", "note_id": "note-child", "note_body_sha256": "1" * 64,
                        "note_revision": 1,
                    })
                bundles.append({
                    "source_root": str(source), "project_root": str(root), "project": "proj",
                    "experiment_id": "exp-%02d" % index, "version": "v1", "already_generated": False,
                    "documents": documents,
                })
                self.assertTrue(manifest.is_file())
            inventory = root / "inventory.json"
            inventory.write_text(json.dumps({"schema_version": 1, "candidate_count": 38, "bundles": bundles}), encoding="utf-8")
            result = B.link_existing_plan(inventory)
            self.assertEqual(result["candidate_count"], 38); self.assertEqual(result["document_count"], 39); self.assertFalse(result["mutation"])
            self.assertEqual(result["proof"]["l2_notes_update_rows"], 0)
            exact = {"schema_version", "bundle_id", "version", "entrypoint", "mode", "documents"}
            self.assertTrue(all(set(request) == exact for request in result["requests"]))
            encoded = json.dumps(result["requests"])
            for forbidden in ("source_root", "project_root", "source_path", "source_sha256", "body", "revision"):
                self.assertNotIn(forbidden, encoded)
            data = json.loads(inventory.read_text()); data["bundles"][0]["documents"].reverse(); inventory.write_text(json.dumps(data))
            with self.assertRaisesRegex(B.BundleError, "complete manifest document set"): B.link_existing_plan(inventory)
            data["bundles"][0]["documents"].reverse(); data["bundles"][0]["documents"][1]["parent_document_id"] = "missing"
            inventory.write_text(json.dumps(data))
            with self.assertRaisesRegex(B.BundleError, "hierarchy"): B.link_existing_plan(inventory)
            data["bundles"][0]["documents"][1]["parent_document_id"] = "report"; inventory.write_text(json.dumps(data))
            data["bundles"][0]["documents"][1]["source_path"] = "REPORT.md"; inventory.write_text(json.dumps(data))
            with self.assertRaisesRegex(B.BundleError, "complete manifest document set"): B.link_existing_plan(inventory)
            data["bundles"][0]["documents"][1]["source_path"] = "child.md"; inventory.write_text(json.dumps(data))
            outside_project = root / "other-project-root"; outside_project.mkdir()
            data["bundles"][0]["project_root"] = str(outside_project); inventory.write_text(json.dumps(data))
            with self.assertRaisesRegex(B.BundleError, "contained by project_root"): B.link_existing_plan(inventory)
            data["bundles"][0]["project_root"] = str(root); inventory.write_text(json.dumps(data))
            data = json.loads(inventory.read_text()); data["bundles"][1]["documents"][0]["note_id"] = "note-00"
            inventory.write_text(json.dumps(data))
            with self.assertRaisesRegex(B.BundleError, "duplicate"): B.link_existing_plan(inventory)
            data["bundles"][1]["documents"][0]["note_id"] = "note-01"
            data["bundles"][1]["project"] = "aliased-project"
            inventory.write_text(json.dumps(data))
            with self.assertRaisesRegex(B.BundleError, "alias collision"): B.link_existing_plan(inventory)
            data["bundles"][1]["project"] = "proj"
            data["bundles"][0]["documents"][0]["source_sha256"] = "f" * 64
            inventory.write_text(json.dumps(data))
            with self.assertRaisesRegex(B.BundleError, "manifest-bound"): B.link_existing_plan(inventory)
            data["bundles"][0]["documents"][0]["source_sha256"] = digest(Path(data["bundles"][0]["source_root"]) / "REPORT.md")
            data["bundles"][0]["already_generated"] = True; inventory.write_text(json.dumps(data))
            with self.assertRaisesRegex(B.BundleError, "already-generated"): B.link_existing_plan(inventory)
            data["bundles"][0]["already_generated"] = False; inventory.write_text(json.dumps(data))
            data = json.loads(inventory.read_text()); data["candidate_count"] = 37; data["bundles"].pop()
            inventory.write_text(json.dumps(data))
            with self.assertRaisesRegex(B.BundleError, "exactly 38"): B.link_existing_plan(inventory)


if __name__ == "__main__":
    unittest.main()
