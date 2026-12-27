from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import copy
import io
import json
import os
import sys
import unittest
import importlib.util

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import artifact_identity as idm
import artifact_manifest as m


def _sha(n):
    return "sha256:" + (str(n) * 64)[:64]


def _valid_document():
    alloc = idm.IdAllocator()
    root_id = alloc.allocate("artifact_root")
    repo_id = alloc.allocate("repository")
    camp_id = alloc.allocate("campaign")
    cyc_id = alloc.allocate("cycle")
    art_id = alloc.allocate("artifact")
    art_id2 = alloc.allocate("artifact")
    arev_id = alloc.allocate("artifact_revision")
    arev_id2 = alloc.allocate("artifact_revision")
    man_id = alloc.allocate("manifest")
    mrev_id = alloc.allocate("manifest_revision")
    prod_id = alloc.allocate("producer")
    evt_id = alloc.allocate("event")
    evt_id2 = alloc.allocate("event")
    strm_id = alloc.allocate("stream")
    ref_id = alloc.allocate("shared_reference")
    rrev_id = alloc.allocate("shared_reference_revision")

    provenance = {
        "source_manifest_id": man_id,
        "source_revision_id": mrev_id,
        "producer_route_id": "r-1",
        "algorithm_version": "v1",
        "schema_version": 1,
        "source_digest": _sha(2),
    }

    return {
        "schema_version": 2,
        "manifest_kind": "artifact.cycle",
        "manifest_id": man_id,
        "manifest_revision_id": mrev_id,
        "repository_id": repo_id,
        "artifact_root_id": root_id,
        "campaign": {
            "campaign_id": camp_id,
            "goal": "g",
            "completion_criterion": {"statement": "s"},
            "title": "t",
            "state": "active",
        },
        "cycle": {
            "cycle_id": cyc_id,
            "campaign_id": camp_id,
            "parent_cycle_id": None,
            "started_on": "2026-08-11T00:00:00Z",
            "input_digest": _sha(0),
            "outcome_criterion": {"required_artifact_roles": ["primary"], "decision_required": False},
            "state": "active",
        },
        "artifacts": [
            {"artifact_id": art_id, "cycle_id": cyc_id, "role": "primary", "type": "doc", "capability": "autopilot-code", "title": "t"},
            {"artifact_id": art_id2, "cycle_id": cyc_id, "role": "secondary", "type": "doc", "capability": "autopilot-code", "title": "t2"},
        ],
        "artifact_revisions": [
            {
                "artifact_revision_id": arev_id,
                "artifact_id": art_id,
                "revision_sequence": 1,
                "content_digest": _sha(1),
                "byte_size": 10,
                "media_type": "text/plain",
                "locator": {"kind": "cycle-relative", "path": "plan.md"},
                "provenance": provenance,
            },
            {
                "artifact_revision_id": arev_id2,
                "artifact_id": art_id2,
                "revision_sequence": 1,
                "content_digest": _sha(3),
                "byte_size": 20,
                "media_type": "text/plain",
                "locator": {"kind": "cycle-relative", "path": "sub/checklist.md"},
                "provenance": provenance,
            },
        ],
        "shared_references": [
            {"shared_reference_id": ref_id, "kind": "shared-spec", "title": "spec"},
        ],
        "shared_reference_revisions": [
            {
                "shared_reference_revision_id": rrev_id,
                "shared_reference_id": ref_id,
                "content_digest": _sha(4),
                "updated_at": "2026-08-11T00:00:00Z",
                "provenance": provenance,
            },
        ],
        "routes": [
            {
                "artifact_root_id": root_id,
                "route_id": "rt-1",
                "route_hash": _sha(5),
                "terminal_marker": "m",
                "terminal_evidence_id": evt_id,
            },
        ],
        "events": [
            {
                "event_id": evt_id,
                "stream_id": strm_id,
                "stream_sequence": 1,
                "event_type": "artifact.revision.recorded",
                "target_id": art_id,
                "actor": {"kind": "producer", "id": "p"},
                "recorded_at": "2026-08-11T00:00:00Z",
                "provenance": provenance,
                "evidence_ids": [],
                "payload": {},
            },
            {
                "event_id": evt_id2,
                "stream_id": strm_id,
                "stream_sequence": 2,
                "event_type": "artifact.revision.recorded",
                "target_id": art_id2,
                "actor": {"kind": "producer", "id": "p"},
                "recorded_at": "2026-08-11T00:01:00Z",
                "provenance": provenance,
                "evidence_ids": [evt_id],
                "payload": {},
            },
        ],
        "producer": {"producer_id": prod_id, "contract_version": "artifact-cycle-manifest/v2", "source_revision": "abc"},
    }


def _codes(report):
    return {v.code for v in report.violations}


class TestPositive(unittest.TestCase):
    def test_accepts_valid_multi_artifact_manifest_with_three_shared_reference_kinds(self):
        for kind in ("shared-spec", "cumulative-analysis", "shared-research"):
            doc = _valid_document()
            doc["shared_references"][0]["kind"] = kind
            report = m.validate(doc)
            self.assertTrue(report.ok, report.violations)


class TestLegacyCampaignMergeFields(unittest.TestCase):
    def test_accepts_legacy_key_and_merged_from(self):
        doc = _valid_document()
        doc["campaign"]["key"] = "ac-cmd-public-data"
        doc["campaign"]["merged_from"] = {
            "campaign_id": "camp_" + "0" * 32,
            "goal": "old goal",
            "key": "legacy:key",
            "locator": "2026-09-03_old",
            "title": "old title",
        }
        report = m.validate(doc)
        self.assertTrue(report.ok, report.violations)

    def test_rejects_unknown_key_inside_legacy_merged_from(self):
        doc = _valid_document()
        doc["campaign"]["merged_from"] = {
            "campaign_id": "camp_" + "0" * 32,
            "goal": "old goal",
            "key": "legacy:key",
            "locator": "2026-09-03_old",
            "title": "old title",
            "bogus": 1,
        }
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))


class TestClosedSchemaUnknownKey(unittest.TestCase):
    def test_rejects_unknown_top_level_key(self):
        doc = _valid_document()
        doc["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_campaign(self):
        doc = _valid_document()
        doc["campaign"]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_cycle(self):
        doc = _valid_document()
        doc["cycle"]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_outcome_criterion(self):
        doc = _valid_document()
        doc["cycle"]["outcome_criterion"]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_artifact_row(self):
        doc = _valid_document()
        doc["artifacts"][0]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_artifact_row_audience_is_optional_and_only_user(self):
        doc = _valid_document()
        self.assertEqual(_codes(m.validate_shape(doc)), set())
        doc["artifacts"][0]["audience"] = "user"
        self.assertEqual(_codes(m.validate_shape(doc)), set())
        doc["artifacts"][0]["audience"] = "agent"
        self.assertIn("wrong-literal", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_artifact_revision_row(self):
        doc = _valid_document()
        doc["artifact_revisions"][0]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_locator(self):
        doc = _valid_document()
        doc["artifact_revisions"][0]["locator"]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_provenance(self):
        doc = _valid_document()
        doc["artifact_revisions"][0]["provenance"]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_shared_reference_row(self):
        doc = _valid_document()
        doc["shared_references"][0]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_shared_reference_revision_row(self):
        doc = _valid_document()
        doc["shared_reference_revisions"][0]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_route_row(self):
        doc = _valid_document()
        doc["routes"][0]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_event_row(self):
        doc = _valid_document()
        doc["events"][0]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_event_actor(self):
        doc = _valid_document()
        doc["events"][0]["actor"]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))

    def test_rejects_unknown_key_in_producer(self):
        doc = _valid_document()
        doc["producer"]["bogus"] = 1
        self.assertIn("unknown-key", _codes(m.validate_shape(doc)))


class TestMissingAndTypes(unittest.TestCase):
    def test_rejects_missing_required_top_level_key(self):
        doc = _valid_document()
        del doc["producer"]
        self.assertIn("missing-key", _codes(m.validate_shape(doc)))

    def test_rejects_missing_required_key_in_event_row(self):
        doc = _valid_document()
        del doc["events"][0]["actor"]
        self.assertIn("missing-key", _codes(m.validate_shape(doc)))

    def test_rejects_wrong_schema_version(self):
        doc = _valid_document()
        doc["schema_version"] = 1
        self.assertIn("wrong-literal", _codes(m.validate_shape(doc)))

    def test_rejects_wrong_manifest_kind(self):
        doc = _valid_document()
        doc["manifest_kind"] = "something.else"
        self.assertIn("wrong-literal", _codes(m.validate_shape(doc)))

    def test_rejects_non_integer_revision_sequence(self):
        doc = _valid_document()
        doc["artifact_revisions"][0]["revision_sequence"] = 1.0
        report = m.validate_shape(doc)
        self.assertTrue({"wrong-type", "value-float-forbidden"} & _codes(report))

    def test_rejects_float_value_anywhere(self):
        doc = _valid_document()
        doc["campaign"]["goal"] = 1.5
        self.assertIn("value-float-forbidden", _codes(m.validate_shape(doc)))

    def test_rejects_malformed_typed_id(self):
        doc = _valid_document()
        doc["manifest_id"] = "not-a-typed-id"
        self.assertIn("malformed-typed-id", _codes(m.validate_shape(doc)))

    def test_rejects_non_rfc3339_recorded_at(self):
        doc = _valid_document()
        doc["events"][0]["recorded_at"] = "2026-08-11 00:00:00"
        self.assertIn("malformed-timestamp", _codes(m.validate_shape(doc)))

    def test_rejects_malformed_media_type(self):
        doc = _valid_document()
        doc["artifact_revisions"][0]["media_type"] = "TEXT/PLAIN; charset=utf-8"
        self.assertIn("malformed-media-type", _codes(m.validate_shape(doc)))

    def test_rejects_oversized_event_payload(self):
        doc = _valid_document()
        doc["events"][0]["payload"] = {"blob": "x" * (70 * 1024)}
        self.assertIn("oversized-payload", _codes(m.validate_shape(doc)))

    def test_rejects_payload_too_deep(self):
        doc = _valid_document()
        nested = {}
        cursor = nested
        for _ in range(20):
            cursor["n"] = {}
            cursor = cursor["n"]
        doc["events"][0]["payload"] = nested
        self.assertIn("payload-too-deep", _codes(m.validate_shape(doc)))


class TestLocatorSafety(unittest.TestCase):
    def _with_path(self, path_value):
        doc = _valid_document()
        doc["artifact_revisions"][0]["locator"]["path"] = path_value
        return doc

    def test_rejects_absolute_locator(self):
        self.assertIn("locator-absolute", _codes(m.validate_locators(self._with_path("/etc/passwd"))))

    def test_rejects_parent_escape_locator(self):
        self.assertIn("locator-dot-segment", _codes(m.validate_locators(self._with_path("../secret"))))

    def test_rejects_dot_segment_locator(self):
        self.assertIn("locator-dot-segment", _codes(m.validate_locators(self._with_path("a/./b"))))

    def test_rejects_backslash_or_control_char_locator(self):
        self.assertIn("locator-backslash", _codes(m.validate_locators(self._with_path("a\\b"))))
        self.assertIn("locator-control-char", _codes(m.validate_locators(self._with_path("a\x01b"))))

    def test_rejects_hidden_component_locator(self):
        self.assertIn("locator-hidden-component", _codes(m.validate_locators(self._with_path(".hidden"))))
        # W7C: `_internal/` (CORE §3 C-INT) is a legitimate cycle-relative component.
        self.assertNotIn("locator-invalid-component", _codes(m.validate_locators(self._with_path("plans/c/_internal/reviews/r.md"))))
        self.assertNotIn("locator-hidden-component", _codes(m.validate_locators(self._with_path("plans/c/_internal/reviews/r.md"))))

    def test_rejects_empty_or_trailing_slash_locator(self):
        self.assertIn("locator-empty", _codes(m.validate_locators(self._with_path(""))))
        self.assertIn("locator-trailing-slash", _codes(m.validate_locators(self._with_path("a/"))))

    def test_payload_names_preserve_dotfiles_without_admitting_path_escape(self):
        for path in ("artifacts/evidence/test-results/.last-run.json",
                     "artifacts/.coverage", "artifacts/.test-cache/result.json"):
            with self.subTest(path=path):
                self.assertTrue(m.validate(self._with_path(path)).ok)
                self.assertTrue(m.validate_locator_path(path).ok)
        for path, code in (
            ("artifacts/../.credentials", "locator-dot-segment"),
            ("artifacts/./result", "locator-dot-segment"),
            ("artifacts//.result", "locator-empty-component"),
            ("artifacts/.result\n", "locator-control-char"),
            ("/artifacts/.result", "locator-absolute"),
            ("artifacts/." + "a" * 255, "locator-invalid-component"),
            ("artifacts-shadow/.result", "locator-hidden-component"),
            (".runtime/result", "locator-hidden-component"),
            (".cycle.json", "locator-hidden-component"),
        ):
            with self.subTest(path=path):
                self.assertIn(code, _codes(m.validate_locators(self._with_path(path))))
                self.assertIn(code, _codes(m.validate_locator_path(path)))

    def test_utf8_payload_names_are_preserved(self):
        paths = ["artifacts/analysis/report/field_0928/audio/공장잡음1.wav",
                 "artifacts/analysis/report/field_0928/fig/測定📈.png"]
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(m.validate_locator_path(path).ok)
                self.assertTrue(m.validate(self._with_path(path)).ok)
        self.assertIn("locator-too-many-components", _codes(
            m.validate_locator_path("artifacts/analysis/" + "nested/" * 40 + "figure.png")))
        self.assertIn("locator-too-many-components", _codes(
            m.validate_locator_path("nested/" * 40 + "legacy.md")))
        self.assertIn("locator-control-char", _codes(
            m.validate_locator_path("artifacts/analysis/report/fig/bad\nname.png")))

    def test_payload_names_keep_research_punctuation_but_not_shell_syntax(self):
        for path in ("artifacts/raw-results/gate/run1/672-122797-0000~0004_doa.npz",
                     "artifacts/raw-results/replay/REL+UP3/rows.csv",
                     "artifacts/_internal/snapshot/examples/input(004).wav",
                     "artifacts/_internal/snapshot/ref/A unified beamformer.pdf",
                     "artifacts/policy/AVG-L8@tL/summary.json",
                     "artifacts/sweep/lr=1e-3,bs=32/metrics.json",
                     "artifacts/ref/" + "b" * 251 + ".pdf"):
            with self.subTest(path=path):
                self.assertTrue(m.validate_locator_path(path).ok)
                self.assertTrue(m.validate(self._with_path(path)).ok)
        for name in ("it's.wav", 'say"hi".txt', "cost$1.csv", "run`id`.log", "a;b.txt",
                     "a|b.txt", "a&b.txt", "a<b.txt", "a>b.txt", "fig*.png", "fig?.png",
                     "fig[1].png", "{a,b}.txt", "take#2.wav", "100%.csv", "b" * 252 + ".pdf"):
            with self.subTest(name=name):
                self.assertIn("locator-invalid-component",
                              _codes(m.validate_locator_path("artifacts/out/" + name)))
        # Cycle-relative names outside artifacts/ keep the legacy grammar.
        self.assertIn("locator-invalid-component",
                      _codes(m.validate_locator_path("notes/A unified beamformer.md")))

    def test_only_exact_historical_design_cycle_locator_is_accepted(self):
        allowed = "artifacts/designs/<cycle>/02_tokens/tokens.json"
        self.assertTrue(m.validate_locator_path(allowed).ok)
        document = self._with_path(allowed)
        self.assertTrue(m.validate(document).ok)
        for path in (
            "artifacts/designs/<cycle>",
            "artifacts/designs/<cycle>-alternative/02_tokens/tokens.json",
            "artifacts/designs/<token>/02_tokens/tokens.json",
            "artifacts/other/<cycle>/tokens.json",
            "designs/<cycle>/02_tokens/tokens.json",
            "artifacts/designs/prefix<cycle>/tokens.json",
        ):
            with self.subTest(path=path):
                self.assertIn("locator-invalid-component", _codes(m.validate_locator_path(path)))

    def test_rejects_reserved_manifest_filename_locator(self):
        self.assertIn("locator-reserved-name", _codes(m.validate_locators(self._with_path("manifest.json"))))

    def test_manifest_basename_is_payload_only_beneath_artifacts(self):
        for path in ("artifacts/manifest.json", "artifacts/_internal/candidate/manifest.json",
                     "artifacts/.cache/manifest.json"):
            with self.subTest(path=path):
                self.assertTrue(m.validate(self._with_path(path)).ok)
                self.assertTrue(m.validate_locator_path(path).ok)

    def test_context_classifier_keeps_control_authority_at_exact_paths(self):
        root = "/private/artifacts"
        campaign = "campaigns/camp"
        cycle = "campaigns/camp/cyc"
        controls = (
            (campaign + "/campaign.json", "control"),
            (campaign + "/campaign.events/000001.json", "control"),
            (campaign + "/campaign.satisfied.json", "control"),
            (cycle + "/.cycle.json", "control"),
            (cycle + "/manifest.json", "control"),
            (".runtime/artifact-producer/v1/cycles/cyc.json", "control"),
        )
        for path, namespace in controls:
            with self.subTest(path=path):
                self.assertTrue(m.classify_artifact_path(root, campaign, cycle, namespace,
                                                         path, "regular").allowed)
        spoof = m.classify_artifact_path(root, campaign, cycle, "control",
                                         cycle + "/artifacts/plans/manifest.json", "regular")
        self.assertFalse(spoof.allowed)
        payload = m.classify_artifact_path(root, campaign, cycle, "payload",
                                           cycle + "/artifacts/plans/manifest.json", "regular")
        self.assertTrue(payload.allowed)
        self.assertFalse(m.classify_artifact_path(root, campaign, cycle, "payload",
                                                  cycle + "/artifacts/link", "symlink").allowed)
        self.assertFalse(m.classify_artifact_path(root, campaign, cycle, "control",
                                                  campaign + "/campaign.events/manifest.json",
                                                  "regular").allowed)
        event = campaign + "/campaign.events/000007.json"
        self.assertTrue(m.classify_artifact_path(root, campaign, None, "control", event,
                                                 "missing", prospective=True).allowed)
        self.assertFalse(m.classify_artifact_path(root, campaign, None, "control", event,
                                                  "symlink", prospective=True).allowed)
        self.assertFalse(m.classify_artifact_path(root, campaign, "campaigns/other/cyc",
                                                  "payload", cycle + "/artifacts/file", "regular").allowed)

    def test_shared_control_and_payload_corpus_has_typed_results(self):
        for namespace, relative, kind, prospective, allowed, reason, _surface_reasons in SHARED_PATH_CORPUS:
            with self.subTest(namespace=namespace, path=relative):
                result = m.classify_artifact_path(
                    "/private/artifacts", "campaigns/camp", "campaigns/camp/cyc",
                    namespace, relative, kind, prospective=prospective)
                self.assertEqual((result.allowed, result.reason), (allowed, reason))
                if namespace == "locator":
                    report = m.validate_locator_path(relative)
                    self.assertEqual(report.ok, allowed)
                    self.assertEqual(_codes(report), set() if allowed else {reason})
                    interim_doc = self._with_path(relative)
                    interim_doc["cycle"]["state"] = "open"
                    for route in interim_doc.get("routes", []):
                        route["terminal_marker"] = "pending"
                        route["terminal_evidence_id"] = ""
                    interim = m.validate_interim(interim_doc)
                    final = m.validate(self._with_path(relative))
                    self.assertEqual(interim.ok, allowed, (relative, interim.violations))
                    self.assertEqual(final.ok, allowed, (relative, final.violations))
                    if not allowed:
                        self.assertIn(reason, _codes(interim), relative)
                        self.assertIn(reason, _codes(final), relative)

    def test_root_support_locator_requires_a_nonempty_valid_tail(self):
        for relative, reason in (
                ("_internal/", "locator-trailing-slash"),
                ("_internal//manifest.json", "locator-empty-component"),
                ("_internal", "locator-empty-tail"),
                ("artifacts", "locator-empty-tail"),
                ("_internal/reviews/bad|name", "locator-invalid-component")):
            with self.subTest(path=relative):
                result = m.classify_artifact_path(
                    "/private/artifacts", "campaigns/camp", "campaigns/camp/cyc",
                    "locator", relative, "regular")
                self.assertEqual((result.allowed, result.reason), (False, reason))
        missing = m.classify_artifact_path(
            "/private/artifacts", "campaigns/camp", "campaigns/camp/cyc",
            "payload", "campaigns/camp/cyc/_internal/reviews/missing.json", "missing")
        self.assertEqual((missing.allowed, missing.reason), (False, "payload-node-not-regular"))
        prospective = m.classify_artifact_path(
            "/private/artifacts", "campaigns/camp", "campaigns/camp/cyc",
            "payload", "campaigns/camp/cyc/_internal/reviews/prospective.json", "missing",
            prospective=True)
        self.assertEqual((prospective.allowed, prospective.reason), (True, None))
        root_only = m.classify_artifact_path(
            "/private/artifacts", "campaigns/camp", "campaigns/camp/cyc",
            "payload", "campaigns/camp/cyc/_internal", "regular")
        self.assertEqual((root_only.allowed, root_only.reason), (False, "outside-cycle-artifacts"))

    def test_rejects_duplicate_locator_path(self):
        doc = _valid_document()
        doc["artifact_revisions"][1]["locator"]["path"] = doc["artifact_revisions"][0]["locator"]["path"]
        self.assertIn("locator-duplicate-path", _codes(m.validate_locators(doc)))


# Single source of expected path decisions reused by the producer, lifecycle,
# admission and reader suites. Paths are root-relative and bindings are fixed in
# the fixture helper above so every surface compares identical typed results.
SHARED_PATH_CORPUS = (
    ("control", "campaigns/camp/campaign.json", "regular", False, True, None, {}),
    ("control", "campaigns/camp/campaign.events/000001.json", "regular", False, True, None, {}),
    ("control", "campaigns/camp/campaign.events/not-numbered.json", "regular", False, False, "campaign-event-path-invalid", {}),
    ("control", "campaigns/camp/campaign.events/1.json", "regular", False, False, "campaign-event-path-invalid", {}),
    ("control", "campaigns/camp/campaign.events/nested/000001.json", "regular", False, False, "campaign-event-path-invalid", {}),
    ("control", "campaigns/camp/campaign.events/nested/notes/manifest.json", "regular", False, False, "campaign-event-path-invalid", {}),
    ("control", "campaigns/camp/campaign.satisfied.json", "regular", False, True, None, {}),
    ("control", "campaigns/camp/cyc/.cycle.json", "regular", False, True, None, {}),
    ("control", "campaigns/camp/cyc/manifest.json", "regular", False, True, None, {}),
    ("control", ".runtime/other/anything.json", "regular", False, True, None, {}),
    ("payload", ".runtime/other/anything.json", "regular", False, False, "outside-cycle-artifacts", {"lifecycle": "locator-hidden-component", "admission": "locator-hidden-component", "producer": "file-outside-artifacts"}),
    ("payload", "campaigns/camp/cyc/artifacts/plans/manifest.json", "regular", False, True, None, {}),
    ("payload", "campaigns/camp/cyc/_internal/reviews/manifest.json", "regular", False, True, None, {}),
    ("payload", "campaigns/camp/cyc/_internal/reviews/report + (8).md", "regular", False, True, None, {}),
    ("payload", "campaigns/camp/cyc/_internal/reviews/prospective.json", "missing", True, True, None, {}),
    ("payload", "campaigns/camp/cyc/_internal", "regular", False, False, "outside-cycle-artifacts", {"admission": "locator-empty-tail", "lifecycle": "locator-empty-tail", "producer": "file-outside-artifacts"}),
    ("payload", "campaigns/camp/cyc/_internal/reviews/bad|name", "regular", False, False, "locator-invalid-component", {}),
    ("locator", "_internal", "regular", False, False, "locator-empty-tail", {"admission": "locator-empty-tail", "lifecycle": "locator-empty-tail", "producer": "file-outside-artifacts"}),
    ("locator", "_internal/reviews/manifest.json", "regular", False, True, None, {}),
    ("locator", "_internal/reviews/report + (8).md", "regular", False, True, None, {}),
    ("locator", "artifacts/manifest.json", "regular", False, True, None, {}),
    ("locator", "artifacts/_internal/candidate/round_1/manifest.json", "regular", False, True, None, {}),
    ("locator", "artifacts/_internal/candidate/round_2/manifest.json", "regular", False, True, None, {}),
    ("locator", "artifacts/.cache/manifest.json", "regular", False, True, None, {}),
    ("locator", "artifacts/designs/<cycle>/02_tokens/tokens.json", "regular", False, True, None, {}),
    ("locator", "artifacts/designs/<cycle>/03_components/reference.html", "regular", False, True, None, {}),
    ("locator", "artifacts/designs/<cycle>-alternative/02_tokens/tokens.json", "regular", False, False, "locator-invalid-component", {"producer": "locator-invalid-component"}),
    ("locator", "artifacts/designs/<token>/02_tokens/tokens.json", "regular", False, False, "locator-invalid-component", {"producer": "locator-invalid-component"}),
    ("locator", "artifacts/other/<cycle>/tokens.json", "regular", False, False, "locator-invalid-component", {"producer": "locator-invalid-component"}),
    ("locator", ".runtime/spoof.json", "regular", False, False, "locator-hidden-component", {"producer": "file-outside-artifacts"}),
    ("locator", "campaigns/camp/.hidden", "regular", False, False, "locator-hidden-component", {"producer": "file-outside-artifacts"}),
    ("locator", "artifacts/../escape", "regular", False, False, "locator-dot-segment", {"producer": "file-outside-artifacts"}),
    ("payload", "campaigns/camp/cyc/artifacts/plans/manifest.json", "regular", False, True, None, {}),
    ("payload", "campaigns/camp/cyc/artifacts/plans/link", "symlink", False, False, "payload-node-not-regular", {"lifecycle": "artifact-symlink-forbidden", "admission": "staging-symlink-forbidden", "producer": "symlink-forbidden"}),
    ("payload", "campaigns/camp/cyc/manifest.json", "regular", False, False, "outside-cycle-artifacts", {"lifecycle": "locator-reserved-name", "admission": "locator-reserved-name", "producer": "file-outside-artifacts"}),
)


def apply_shared_path_corpus(testcase):
    for namespace, relative, kind, prospective, allowed, reason, _surface_reasons in SHARED_PATH_CORPUS:
        with testcase.subTest(namespace=namespace, path=relative):
            result = m.classify_artifact_path(
                "/private/artifacts", "campaigns/camp", "campaigns/camp/cyc",
                namespace, relative, kind, prospective=prospective)
            testcase.assertEqual((result.allowed, result.reason), (allowed, reason))


class TestOrphanAndCompleteness(unittest.TestCase):
    def test_rejects_orphan_artifact_revision(self):
        doc = _valid_document()
        doc["artifact_revisions"][0]["artifact_id"] = "art_" + "9" * 32
        self.assertIn("orphan-artifact-revision", _codes(m.validate_lineage(doc)))

    def test_rejects_cycle_campaign_id_mismatch(self):
        doc = _valid_document()
        doc["cycle"]["campaign_id"] = "camp_" + "9" * 32
        self.assertIn("cycle-campaign-id-mismatch", _codes(m.validate_lineage(doc)))

    def test_rejects_artifact_cycle_id_mismatch(self):
        doc = _valid_document()
        doc["artifacts"][0]["cycle_id"] = "cyc_" + "9" * 32
        self.assertIn("artifact-cycle-id-mismatch", _codes(m.validate_lineage(doc)))

    def test_rejects_orphan_shared_reference_revision(self):
        doc = _valid_document()
        doc["shared_reference_revisions"][0]["shared_reference_id"] = "ref_" + "9" * 32
        self.assertIn("orphan-shared-reference-revision", _codes(m.validate_lineage(doc)))

    def test_rejects_route_root_id_mismatch(self):
        doc = _valid_document()
        doc["routes"][0]["artifact_root_id"] = "root_" + "9" * 32
        self.assertIn("route-root-id-mismatch", _codes(m.validate_lineage(doc)))

    def test_rejects_event_target_id_not_declared(self):
        doc = _valid_document()
        doc["events"][0]["target_id"] = "art_" + "9" * 32
        self.assertIn("event-target-id-not-declared", _codes(m.validate_lineage(doc)))

    def test_rejects_unresolvable_evidence_id(self):
        doc = _valid_document()
        doc["events"][0]["evidence_ids"] = ["evt_" + "9" * 32]
        self.assertIn("unresolvable-evidence-id", _codes(m.validate_lineage(doc)))

    def test_rejects_completed_cycle_missing_required_role(self):
        doc = _valid_document()
        doc["cycle"]["state"] = "completed"
        doc["cycle"]["outcome_criterion"]["required_artifact_roles"] = ["primary", "tertiary"]
        doc["events"].append(
            {
                "event_id": "evt_" + "8" * 32,
                "stream_id": doc["events"][0]["stream_id"],
                "stream_sequence": 3,
                "event_type": "cycle.completed",
                "target_id": doc["cycle"]["cycle_id"],
                "actor": {"kind": "user", "id": "u"},
                "recorded_at": "2026-08-11T00:02:00Z",
                "provenance": doc["events"][0]["provenance"],
                "evidence_ids": [],
                "payload": {},
            }
        )
        doc["events"].append(
            {
                "event_id": "evt_" + "7" * 32,
                "stream_id": doc["events"][0]["stream_id"],
                "stream_sequence": 4,
                "event_type": "route.terminal.recorded",
                "target_id": doc["cycle"]["cycle_id"],
                "actor": {"kind": "producer", "id": "p"},
                "recorded_at": "2026-08-11T00:03:00Z",
                "provenance": doc["events"][0]["provenance"],
                "evidence_ids": [],
                "payload": {},
            }
        )
        self.assertIn("cycle-completion-incomplete", _codes(m.validate_lineage(doc)))

    def test_rejects_completed_cycle_without_terminal_route_evidence(self):
        doc = _valid_document()
        doc["cycle"]["state"] = "completed"
        doc["cycle"]["outcome_criterion"]["required_artifact_roles"] = []
        doc["events"].append(
            {
                "event_id": "evt_" + "8" * 32,
                "stream_id": doc["events"][0]["stream_id"],
                "stream_sequence": 3,
                "event_type": "cycle.completed",
                "target_id": doc["cycle"]["cycle_id"],
                "actor": {"kind": "user", "id": "u"},
                "recorded_at": "2026-08-11T00:02:00Z",
                "provenance": doc["events"][0]["provenance"],
                "evidence_ids": [],
                "payload": {},
            }
        )
        self.assertIn("cycle-completion-incomplete", _codes(m.validate_lineage(doc)))

    def test_rejects_completed_cycle_without_decision_event(self):
        doc = _valid_document()
        doc["cycle"]["state"] = "completed"
        doc["cycle"]["outcome_criterion"]["required_artifact_roles"] = []
        doc["cycle"]["outcome_criterion"]["decision_required"] = True
        doc["events"].append(
            {
                "event_id": "evt_" + "8" * 32,
                "stream_id": doc["events"][0]["stream_id"],
                "stream_sequence": 3,
                "event_type": "cycle.completed",
                "target_id": doc["cycle"]["cycle_id"],
                "actor": {"kind": "user", "id": "u"},
                "recorded_at": "2026-08-11T00:02:00Z",
                "provenance": doc["events"][0]["provenance"],
                "evidence_ids": [],
                "payload": {},
            }
        )
        doc["events"].append(
            {
                "event_id": "evt_" + "7" * 32,
                "stream_id": doc["events"][0]["stream_id"],
                "stream_sequence": 4,
                "event_type": "route.terminal.recorded",
                "target_id": doc["cycle"]["cycle_id"],
                "actor": {"kind": "producer", "id": "p"},
                "recorded_at": "2026-08-11T00:03:00Z",
                "provenance": doc["events"][0]["provenance"],
                "evidence_ids": [],
                "payload": {},
            }
        )
        self.assertIn("cycle-completion-incomplete", _codes(m.validate_lineage(doc)))


def _completed(doc, required_roles):
    doc["cycle"]["state"] = "completed"
    doc["cycle"]["outcome_criterion"]["required_artifact_roles"] = required_roles
    for sequence, event_id, event_type, actor in (
        (3, "evt_" + "8" * 32, "cycle.completed", {"kind": "user", "id": "u"}),
        (4, "evt_" + "7" * 32, "route.terminal.recorded", {"kind": "producer", "id": "p"}),
    ):
        doc["events"].append(
            {
                "event_id": event_id,
                "stream_id": doc["events"][0]["stream_id"],
                "stream_sequence": sequence,
                "event_type": event_type,
                "target_id": doc["cycle"]["cycle_id"],
                "actor": actor,
                "recorded_at": "2026-08-11T00:0{0}:00Z".format(sequence - 1),
                "provenance": doc["events"][0]["provenance"],
                "evidence_ids": [],
                "payload": {},
            }
        )
    return doc


class TestCompletedCycleRoles(unittest.TestCase):
    def test_every_required_role_with_a_revision_completes_the_cycle(self):
        doc = _completed(_valid_document(), ["primary", "secondary"])
        self.assertNotIn("cycle-completion-incomplete", _codes(m.validate_lineage(doc)))

    def test_a_repeated_artifact_id_keeps_the_role_of_its_first_row(self):
        doc = _completed(_valid_document(), ["tertiary"])
        doc["artifacts"].append(dict(doc["artifacts"][0], role="tertiary"))
        self.assertIn("cycle-completion-incomplete", _codes(m.validate_lineage(doc)))

    def test_role_lookup_reads_each_artifact_row_a_bounded_number_of_times(self):
        # A completed cycle can hold hundreds of thousands of files; a scan of
        # artifacts[] per revision kept such a closure busy for hours.
        class CountingRow(dict):
            reads = 0

            def get(self, *args):
                CountingRow.reads += 1
                return super().get(*args)

        doc = _completed(_valid_document(), ["primary"])
        alloc = idm.IdAllocator()
        artifact, revision = doc["artifacts"][1], doc["artifact_revisions"][1]
        for _ in range(2000):
            artifact_id = alloc.allocate("artifact")
            doc["artifacts"].append(dict(artifact, artifact_id=artifact_id))
            doc["artifact_revisions"].append(
                dict(revision, artifact_id=artifact_id,
                     artifact_revision_id=alloc.allocate("artifact_revision"))
            )
        doc["artifacts"] = [CountingRow(row) for row in doc["artifacts"]]
        self.assertNotIn("cycle-completion-incomplete", _codes(m.validate_lineage(doc)))
        # The per-revision scan read about two million rows here.
        self.assertLess(CountingRow.reads, 20 * len(doc["artifacts"]))


class TestDuplicatesAndSequence(unittest.TestCase):
    def test_rejects_duplicate_stable_id_within_manifest(self):
        doc = _valid_document()
        doc["artifacts"][1]["artifact_id"] = doc["artifacts"][0]["artifact_id"]
        self.assertIn("duplicate-stable-id", _codes(m.validate_lineage(doc)))

    def test_rejects_reused_revision_id_within_manifest(self):
        doc = _valid_document()
        doc["artifact_revisions"][1]["artifact_revision_id"] = doc["artifact_revisions"][0]["artifact_revision_id"]
        self.assertIn("reused-revision-id", _codes(m.validate_lineage(doc)))

    def test_rejects_reused_event_id_within_manifest(self):
        doc = _valid_document()
        doc["events"][1]["event_id"] = doc["events"][0]["event_id"]
        self.assertIn("reused-event-id", _codes(m.validate_lineage(doc)))
        self.assertIn("event-id-reused", _codes(m.validate_events(doc)))

    def test_rejects_non_monotonic_stream_sequence(self):
        doc = _valid_document()
        doc["events"][0]["stream_sequence"] = 2
        doc["events"][1]["stream_sequence"] = 1
        self.assertIn("event-sequence-nonmonotonic", _codes(m.validate_events(doc)))

    def test_rejects_gap_in_stream_sequence(self):
        doc = _valid_document()
        doc["events"][1]["stream_sequence"] = 3
        self.assertIn("event-sequence-gap", _codes(m.validate_events(doc)))

    def test_rejects_duplicate_stream_sequence(self):
        doc = _valid_document()
        doc["events"][1]["stream_sequence"] = 1
        self.assertIn("event-sequence-duplicate", _codes(m.validate_events(doc)))

    def test_rejects_revision_sequence_not_starting_at_one(self):
        doc = _valid_document()
        doc["artifact_revisions"][0]["revision_sequence"] = 2
        self.assertIn("revision-append-out-of-scope", _codes(m.validate_lineage(doc)))

    def test_rejects_duplicate_route_composite_within_manifest(self):
        doc = _valid_document()
        doc["routes"].append(dict(doc["routes"][0]))
        self.assertIn("duplicate-route-composite", _codes(m.validate_lineage(doc)))


class TestCampaignClosureFold(unittest.TestCase):
    def _event(self, kind, sequence, event_id, **extra):
        row = {"event_type": kind, "stream_sequence": sequence, "event_id": event_id,
               "actor": {"kind": "producer"}, "payload": {}}
        row.update(extra)
        return row

    def test_empty_stream_is_active(self):
        self.assertEqual(m.fold_campaign_closure([]).state, "active")

    def test_producer_can_satisfy(self):
        folded = m.fold_campaign_closure([self._event("campaign.satisfied", 1, "e1")])
        self.assertEqual((folded.state, folded.last_satisfied["event_id"], folded.error),
                         ("satisfied", "e1", None))

    def test_reopen_after_satisfaction_is_active(self):
        close = self._event("campaign.satisfied", 1, "e1")
        reopen = self._event("campaign.reopened", 2, "e2", payload={"reopens_event_id": "e1"})
        self.assertEqual(m.fold_campaign_closure([close, reopen]).state, "active")

    def test_satisfy_while_satisfied_is_invalid(self):
        events = [self._event("campaign.satisfied", 1, "e1"),
                  self._event("campaign.satisfied", 2, "e2")]
        self.assertEqual(m.fold_campaign_closure(events).error[1], "satisfied-while-satisfied")

    def test_reopen_while_active_is_invalid(self):
        event = self._event("campaign.reopened", 1, "e1", payload={"reopens_event_id": "e0"})
        self.assertEqual(m.fold_campaign_closure([event]).error[1], "reopened-while-active")

    def test_reopen_must_reference_last_satisfaction_and_not_revoke(self):
        close = self._event("campaign.satisfied", 1, "e1")
        wrong = self._event("campaign.reopened", 2, "e2", payload={"reopens_event_id": "wrong"})
        self.assertEqual(m.fold_campaign_closure([close, wrong]).error[1], "reopens-event-id-mismatch")
        revoke = self._event("campaign.reopened", 2, "e2", payload={"reopens_event_id": "e1"},
                             revokes_event_id="e1")
        self.assertEqual(m.fold_campaign_closure([close, revoke]).error[1], "reopen-correction-field")

    def test_manifest_accepts_v1_reopen_then_v2_close_and_active_projection(self):
        doc = _valid_document()
        campaign_id = doc["campaign"]["campaign_id"]
        stream = doc["events"][0]["stream_id"]
        provenance = doc["events"][0]["provenance"]
        def closure(seq, event_id, event_type, actor, payload):
            return {"event_id": event_id, "stream_id": stream, "stream_sequence": seq,
                    "event_type": event_type, "target_id": campaign_id, "actor": actor,
                    "recorded_at": f"2026-08-11T00:0{seq}:00Z", "provenance": provenance,
                    "evidence_ids": [], "payload": payload}
        close_v1 = closure(3, "evt_" + "a" * 32, "campaign.satisfied",
                           {"kind": "user", "id": "legacy"}, {})
        reopen = closure(4, "evt_" + "b" * 32, "campaign.reopened",
                         {"kind": "producer", "id": "route:rt-1"},
                         {"reopens_event_id": close_v1["event_id"]})
        close_v2 = closure(5, "evt_" + "c" * 32, "campaign.satisfied",
                           {"kind": "producer", "id": "agent:test"}, {})
        doc["events"].extend([close_v1, reopen, close_v2])
        doc["campaign"]["state"] = "satisfied"
        self.assertNotIn("illegal-transition", _codes(m.validate_lineage(doc)))
        doc["campaign"]["state"] = "active"
        self.assertNotIn("campaign-event-transition-invalid", _codes(m.validate_lineage(doc)))

    def test_manifest_rejects_satisfied_projection_after_reopen(self):
        doc = _valid_document()
        campaign_id = doc["campaign"]["campaign_id"]
        stream = doc["events"][0]["stream_id"]
        provenance = doc["events"][0]["provenance"]
        close = {"event_id": "evt_" + "a" * 32, "stream_id": stream, "stream_sequence": 3,
                 "event_type": "campaign.satisfied", "target_id": campaign_id,
                 "actor": {"kind": "producer", "id": "agent:test"},
                 "recorded_at": "2026-08-11T00:03:00Z", "provenance": provenance,
                 "evidence_ids": [], "payload": {}}
        reopen = {"event_id": "evt_" + "b" * 32, "stream_id": stream, "stream_sequence": 4,
                  "event_type": "campaign.reopened", "target_id": campaign_id,
                  "actor": {"kind": "producer", "id": "route:rt-1"},
                  "recorded_at": "2026-08-11T00:04:00Z", "provenance": provenance,
                  "evidence_ids": [], "payload": {"reopens_event_id": close["event_id"]}}
        doc["events"].extend([close, reopen])
        doc["campaign"]["state"] = "satisfied"
        self.assertIn("campaign-satisfaction-unauthorized", _codes(m.validate_lineage(doc)))


class TestTransitions(unittest.TestCase):
    def test_rejects_declared_state_unreachable_from_events(self):
        doc = _valid_document()
        doc["cycle"]["state"] = "completed"
        self.assertIn("illegal-transition", _codes(m.validate_lineage(doc)))

    def test_rejects_unknown_event_type(self):
        doc = _valid_document()
        doc["events"][0]["event_type"] = "not.a.real.type"
        self.assertIn("wrong-value", _codes(m.validate_shape(doc)))

    def test_producer_satisfied_actor_is_authorized(self):
        doc = _valid_document()
        doc["campaign"]["state"] = "satisfied"
        doc["events"].append(
            {
                "event_id": "evt_" + "8" * 32,
                "stream_id": doc["events"][0]["stream_id"],
                "stream_sequence": 3,
                "event_type": "campaign.satisfied",
                "target_id": doc["campaign"]["campaign_id"],
                "actor": {"kind": "producer", "id": "p"},
                "recorded_at": "2026-08-11T00:02:00Z",
                "provenance": doc["events"][0]["provenance"],
                "evidence_ids": [],
                "payload": {},
            }
        )
        self.assertNotIn("campaign-satisfaction-unauthorized", _codes(m.validate_lineage(doc)))

    def test_system_actor_satisfied_is_unauthorized(self):
        doc = _valid_document()
        doc["campaign"]["state"] = "satisfied"
        row = dict(doc["events"][0])
        row.update(event_id="evt_" + "8" * 32, stream_sequence=3,
                   event_type="campaign.satisfied", target_id=doc["campaign"]["campaign_id"],
                   actor={"kind": "system", "id": "system"}, payload={})
        doc["events"].append(row)
        self.assertIn("campaign-event-transition-invalid", _codes(m.validate_lineage(doc)))

    def test_rejects_transition_out_of_terminal_state(self):
        """A stream that reaches a terminal state cannot transition again.

        `cycle.completed` at sequence 2 is terminal for that stream; a later
        `cycle.abandoned` at sequence 3 on the SAME stream is a transition out
        of a terminal state and must be refused (D-10 cycle completion).
        """
        doc = _valid_document()
        stream_id = doc["events"][0]["stream_id"]
        provenance = doc["events"][0]["provenance"]
        cycle_id = doc["cycle"]["cycle_id"]
        for seq, event_type, suffix in (
            (2, "cycle.completed", "a"),
            (3, "cycle.abandoned", "b"),
        ):
            doc["events"].append(
                {
                    "event_id": "evt_" + (suffix * 32),
                    "stream_id": stream_id,
                    "stream_sequence": seq,
                    "event_type": event_type,
                    "target_id": cycle_id,
                    "actor": {"kind": "producer", "id": "p"},
                    "recorded_at": "2026-08-11T00:0{0}:00Z".format(seq),
                    "provenance": provenance,
                    "evidence_ids": [],
                    "payload": {},
                }
            )
        self.assertIn("illegal-transition", _codes(m.validate_lineage(doc)))


class TestSupersedeRevoke(unittest.TestCase):
    def _extra_event(self, doc, **overrides):
        base = {
            "event_id": "evt_" + "8" * 32,
            "stream_id": doc["events"][0]["stream_id"],
            "stream_sequence": 3,
            "event_type": "user.correction.recorded",
            "target_id": doc["events"][0]["event_id"],
            "actor": {"kind": "user", "id": "u"},
            "recorded_at": "2026-08-11T00:02:00Z",
            "provenance": doc["events"][0]["provenance"],
            "evidence_ids": [],
            "payload": {},
        }
        base.update(overrides)
        return base

    def test_rejects_self_supersession(self):
        doc = _valid_document()
        doc["events"][0]["supersedes_event_id"] = doc["events"][0]["event_id"]
        self.assertIn("event-self-supersession", _codes(m.validate_events(doc)))

    def test_rejects_both_supersedes_and_revokes(self):
        doc = _valid_document()
        doc["events"][1]["supersedes_event_id"] = doc["events"][0]["event_id"]
        doc["events"][1]["revokes_event_id"] = doc["events"][0]["event_id"]
        self.assertIn("event-supersede-and-revoke", _codes(m.validate_events(doc)))

    def test_rejects_dangling_supersedes_target(self):
        doc = _valid_document()
        doc["events"][1]["supersedes_event_id"] = "evt_" + "9" * 32
        self.assertIn("event-dangling-supersession-target", _codes(m.validate_events(doc)))

    def test_rejects_double_supersession_of_same_event(self):
        doc = _valid_document()
        doc["events"][1]["supersedes_event_id"] = doc["events"][0]["event_id"]
        doc["events"].append(self._extra_event(doc, supersedes_event_id=doc["events"][0]["event_id"]))
        self.assertIn("event-double-supersession", _codes(m.validate_events(doc)))

    def test_rejects_curator_actor_revoking_user_event(self):
        doc = _valid_document()
        doc["events"][0]["actor"] = {"kind": "user", "id": "u"}
        doc["events"][1]["actor"] = {"kind": "curator-proposal-accepted", "id": "c"}
        doc["events"][1]["revokes_event_id"] = doc["events"][0]["event_id"]
        self.assertIn("event-supersession-unauthorized", _codes(m.validate_events(doc)))

    def test_rejects_producer_actor_revoking_user_event(self):
        # F4/D-11: user-correction precedence binds every non-user actor, not
        # only the curator lane.
        doc = _valid_document()
        doc["events"][0]["actor"] = {"kind": "user", "id": "u"}
        doc["events"][1]["actor"] = {"kind": "producer", "id": "p"}
        doc["events"][1]["revokes_event_id"] = doc["events"][0]["event_id"]
        self.assertIn("event-supersession-unauthorized", _codes(m.validate_events(doc)))

    def test_rejects_system_actor_superseding_user_event(self):
        doc = _valid_document()
        doc["events"][0]["actor"] = {"kind": "user", "id": "u"}
        doc["events"][1]["actor"] = {"kind": "system", "id": "s"}
        doc["events"][1]["supersedes_event_id"] = doc["events"][0]["event_id"]
        self.assertIn("event-supersession-unauthorized", _codes(m.validate_events(doc)))

    def test_rejects_same_stream_supersession_of_later_event(self):
        # Round-2: a same-stream supersession must come after its target;
        # "later" is deterministic stream order, not recorded_at prose.
        doc = _valid_document()
        doc["events"][0]["supersedes_event_id"] = doc["events"][1]["event_id"]
        self.assertIn("event-supersession-not-later", _codes(m.validate_events(doc)))

    def test_allows_user_actor_superseding_user_event(self):
        doc = _valid_document()
        doc["events"][0]["actor"] = {"kind": "user", "id": "u"}
        doc["events"][1]["actor"] = {"kind": "user", "id": "u"}
        doc["events"][1]["supersedes_event_id"] = doc["events"][0]["event_id"]
        self.assertNotIn("event-supersession-unauthorized", _codes(m.validate_events(doc)))


class TestDeterminism(unittest.TestCase):
    def test_canonical_bytes_are_key_order_independent(self):
        a = {"b": 1, "a": 2}
        b = {"a": 2, "b": 1}
        self.assertEqual(m.canonical_bytes(a), m.canonical_bytes(b))

    def test_canonical_bytes_utf8_and_single_trailing_newline(self):
        data = m.canonical_bytes({"k": "한"})
        self.assertTrue(data.endswith(b"\n"))
        self.assertEqual(data.count(b"\n"), 1)
        self.assertIn("한".encode("utf-8"), data)

    def test_validate_twice_is_byte_identical(self):
        doc = _valid_document()
        r1 = m.validate(doc)
        r2 = m.validate(doc)
        self.assertEqual(json.dumps(r1.to_payload()), json.dumps(r2.to_payload()))

    def test_violations_are_sorted_deterministically(self):
        doc = _valid_document()
        del doc["producer"]
        doc["bogus"] = 1
        report = m.validate_shape(doc)
        codes_paths = [(v.code, v.path) for v in report.violations]
        self.assertEqual(codes_paths, sorted(codes_paths))

    def test_fold_orders_by_stream_sequence_not_recorded_at(self):
        doc = _valid_document()
        doc["events"][0]["recorded_at"] = "2026-08-11T23:00:00Z"
        doc["events"][1]["recorded_at"] = "2026-08-11T00:00:00Z"
        folded = m.fold_events(doc)
        self.assertEqual([e["event_id"] for e in folded], [doc["events"][0]["event_id"], doc["events"][1]["event_id"]])

    def test_fold_ignores_unauthorized_supersession_of_user_event(self):
        # F4/D-11: even called standalone, fold never lets a producer/system
        # link remove a user event; only a user event can.
        doc = _valid_document()
        doc["events"][0]["actor"] = {"kind": "user", "id": "u"}
        doc["events"][1]["actor"] = {"kind": "producer", "id": "p"}
        doc["events"][1]["revokes_event_id"] = doc["events"][0]["event_id"]
        folded = m.fold_events(doc)
        self.assertIn(doc["events"][0]["event_id"], [e["event_id"] for e in folded])

    def test_fold_applies_authorized_user_supersession(self):
        doc = _valid_document()
        doc["events"][0]["actor"] = {"kind": "user", "id": "u"}
        doc["events"][1]["actor"] = {"kind": "user", "id": "u"}
        doc["events"][1]["supersedes_event_id"] = doc["events"][0]["event_id"]
        folded = m.fold_events(doc)
        self.assertNotIn(doc["events"][0]["event_id"], [e["event_id"] for e in folded])

    def test_enum_unhashable_value_rejected_not_crash(self):
        # F1a: an unhashable enum candidate must be a wrong-value violation,
        # never a TypeError escaping the validator.
        doc = _valid_document()
        doc["events"][0]["event_type"] = []
        report = m.validate(doc)
        self.assertFalse(report.ok)
        self.assertIn("wrong-value", {v.code for v in report.violations})

    def test_enum_unhashable_actor_kind_rejected_not_crash(self):
        doc = _valid_document()
        doc["events"][0]["actor"] = {"kind": {}, "id": "x"}
        report = m.validate(doc)
        self.assertFalse(report.ok)
        self.assertIn("wrong-value", {v.code for v in report.violations})

    def test_fold_is_stable_under_input_shuffle(self):
        doc = _valid_document()
        shuffled = copy.deepcopy(doc)
        shuffled["events"] = list(reversed(shuffled["events"]))
        self.assertEqual(m.fold_events(doc), m.fold_events(shuffled))

    def test_fold_twice_is_byte_identical(self):
        doc = _valid_document()
        f1 = json.dumps(m.fold_events(doc))
        f2 = json.dumps(m.fold_events(doc))
        self.assertEqual(f1, f2)


class TestDeclaredHelpers(unittest.TestCase):
    def test_declared_ids_covers_all_kinds_present(self):
        doc = _valid_document()
        ids = m.declared_ids(doc)
        self.assertEqual(ids[doc["campaign"]["campaign_id"]], "campaign")
        self.assertEqual(ids[doc["cycle"]["cycle_id"]], "cycle")
        self.assertEqual(ids[doc["artifacts"][0]["artifact_id"]], "artifact")

    def test_declared_routes_and_streams(self):
        doc = _valid_document()
        self.assertIn((doc["artifact_root_id"], "rt-1"), m.declared_routes(doc))
        streams = m.declared_streams(doc)
        self.assertEqual(streams[doc["events"][0]["stream_id"]], (1, 2))


class TestUpdateDocument(unittest.TestCase):
    """§45 D-124: the document a closed cycle publishes after its files changed."""

    def _pair(self):
        import copy
        before = _valid_document()
        after = copy.deepcopy(before)
        after["manifest_revision_id"] = "mrev_" + "d" * 32
        return before, after

    def _historical_handoff_pair(self):
        before = _valid_document()
        before["cycle"]["state"] = "abandoned"
        before["routes"][0]["terminal_marker"] = "pending"
        before["routes"][0]["terminal_evidence_id"] = ""
        after = copy.deepcopy(before)
        after["manifest_revision_id"] = idm.IdAllocator().allocate("manifest_revision")
        after["cycle"]["state"] = "completed"
        allocator = idm.IdAllocator()
        route_id = "rt-successor"
        route_hash = _sha(6)
        marker = _sha(7)
        cycle_id = after["cycle"]["cycle_id"]
        provenance = copy.deepcopy(after["events"][0]["provenance"])
        provenance["source_manifest_id"] = before["manifest_id"]
        provenance["source_revision_id"] = after["manifest_revision_id"]
        provenance["producer_route_id"] = route_id
        cycle_event = {
            "event_id": allocator.allocate("event"), "stream_id": allocator.allocate("stream"),
            "stream_sequence": 1, "event_type": "cycle.completed", "target_id": cycle_id,
            "actor": {"kind": "producer", "id": after["producer"]["producer_id"]},
            "recorded_at": "2026-08-11T00:02:00Z", "provenance": copy.deepcopy(provenance),
            "evidence_ids": [], "payload": {},
        }
        terminal_event = {
            "event_id": allocator.allocate("event"), "stream_id": allocator.allocate("stream"),
            "stream_sequence": 1, "event_type": "route.terminal.recorded", "target_id": cycle_id,
            "actor": {"kind": "system", "id": "capability-route"},
            "recorded_at": "2026-08-11T00:02:01Z", "provenance": copy.deepcopy(provenance),
            "evidence_ids": [], "payload": {
                "artifact_root_id": after["artifact_root_id"], "route_id": route_id,
                "route_hash": route_hash, "outcome_digest": _sha(8),
                "terminal_marker_digest": marker,
            },
        }
        after["routes"].append({
            "artifact_root_id": after["artifact_root_id"], "route_id": route_id,
            "route_hash": route_hash, "terminal_marker": marker,
            "terminal_evidence_id": terminal_event["event_id"],
        })
        after["events"].extend([cycle_event, terminal_event])
        return before, after

    def test_removed_artifacts_leave_references_that_earlier_copies_resolve(self):
        before, after = self._pair()
        after["artifacts"], after["artifact_revisions"] = [], []
        self.assertFalse(m.validate(after).ok)
        self.assertFalse(m.validate_update(after, previous=before).ok)
        self.assertTrue(m.validate_update(after, preserved=[before], previous=before).ok)
        # An already-published document is read without its copies (a copy may be lost).
        self.assertTrue(m.validate_update(after, published=True).ok)

    def test_only_what_a_document_newly_drops_is_looked_up(self):
        first, second = self._pair()
        second["artifacts"], second["artifact_revisions"] = [], []
        third = copy.deepcopy(second)
        third["manifest_revision_id"] = "mrev_" + "3" * 32
        # `second` left the dropped rows to `first` and was published so: `third` keeps its events and is not
        # asked again, whether or not `first` can still be read.
        self.assertTrue(m.validate_update(third, preserved=[second], previous=second).ok)
        self.assertTrue(m.validate_update(third, previous=second).ok)
        # A new event that names something no document declares is still refused.
        stray = copy.deepcopy(third)
        stray["events"].append(dict(stray["events"][-1], event_id="evt_" + "4" * 32, stream_id="strm_" + "4" * 32,
                                    target_id="art_" + "4" * 32))
        self.assertIn("event-target-id-not-declared",
                      _codes(m.validate_update(stray, preserved=[first, second], previous=second)))
        # Copies are read in the order given, and no further than the one that answers.
        read = []

        def copies():
            for name, old in (("first", first), ("older", first)):
                read.append(name)
                yield old
        self.assertTrue(m.validate_update(second, preserved=copies(), previous=first).ok)
        self.assertEqual(read, ["first"])
        self.assertTrue(m.validate_update(second, preserved=copies(), published=True).ok)
        self.assertEqual(read, ["first"])

    def test_earlier_events_and_routes_are_kept_exactly(self):
        before, after = self._pair()
        self.assertTrue(m.validate_update(after, preserved=[before], previous=before).ok)
        dropped = json.loads(json.dumps(after))
        dropped["events"] = dropped["events"][1:]
        self.assertIn("update-earlier-events-changed",
                      _codes(m.validate_update(dropped, preserved=[before], previous=before)))
        changed = json.loads(json.dumps(after))
        changed["events"][0]["payload"] = {"edited": True}
        self.assertIn("update-earlier-events-changed",
                      _codes(m.validate_update(changed, preserved=[before], previous=before)))
        moved = json.loads(json.dumps(after))
        moved["routes"][0]["terminal_marker"] = "other"
        self.assertIn("update-earlier-routes-changed",
                      _codes(m.validate_update(moved, preserved=[before], previous=before)))

    def test_only_explicitly_retired_artifact_recordings_may_be_compacted(self):
        before, after = self._pair()
        artifact_ids = {row["artifact_id"] for row in before["artifact_revisions"]}
        after["events"] = []
        self.assertIn("update-earlier-events-changed",
                      _codes(m.validate_update(after, preserved=[before], previous=before)))
        self.assertTrue(m.validate_update(after, preserved=[before], previous=before,
                                          retired_artifact_ids=artifact_ids).ok)
        changed_survivor = json.loads(json.dumps(before))
        changed_survivor["events"][1]["payload"] = {"modified": True}
        self.assertIn("update-earlier-events-changed",
                      _codes(m.validate_update(changed_survivor, preserved=[before], previous=before,
                                               retired_artifact_ids={"art_" + "f" * 32})))
        tampered = json.loads(json.dumps(before))
        tampered["events"][1]["event_type"] = "cycle.completed"
        self.assertTrue(
            _codes(m.validate_update(tampered, preserved=[before], previous=before,
                                     retired_artifact_ids={before["events"][1]["target_id"]}))
            & {"update-earlier-events-changed", "update-event-type-not-allowed"})

    def test_retired_recording_survives_evidence_closure_and_stream_prefix(self):
        before, after = self._pair()
        retired = before["artifact_revisions"][0]["artifact_id"]
        first, second = before["events"][:2]
        first.update(stream_id="strm_" + "a" * 32, stream_sequence=1, target_id=retired)
        second.update(stream_id=first["stream_id"], stream_sequence=2,
                      evidence_ids=[first["event_id"]])
        after["events"] = json.loads(json.dumps(before["events"]))
        dispensable = m.dispensable_retired_recording_ids(before["events"], {retired})
        self.assertNotIn(first["event_id"], dispensable)
        after["events"] = [row for row in after["events"] if row["event_id"] not in dispensable]
        self.assertTrue(m.validate_update(after, preserved=[before], previous=before,
                                          retired_artifact_ids={retired}).ok)

    def test_compaction_keeps_prefix_needed_to_prevent_later_sequence_gap(self):
        before, after = self._pair()
        retired = before["artifact_revisions"][0]["artifact_id"]
        first, second = before["events"][:2]
        first.update(stream_id="strm_" + "b" * 32, stream_sequence=1, target_id=retired)
        second.update(stream_id=first["stream_id"], stream_sequence=2, evidence_ids=[])
        before["events"] = json.loads(json.dumps(before["events"]))
        after["events"] = json.loads(json.dumps(before["events"]))
        dispensable = m.dispensable_retired_recording_ids(before["events"], {retired})
        self.assertNotIn(first["event_id"], dispensable)
        self.assertTrue(m.validate_update(after, preserved=[before], previous=before,
                                          retired_artifact_ids={retired}).ok)
        broken = json.loads(json.dumps(after))
        broken["events"] = [row for row in broken["events"] if row["event_id"] != first["event_id"]]
        self.assertIn("event-sequence-gap", _codes(m.validate_update(broken, published=True)))

    def test_only_revision_or_later_terminal_records_may_follow(self):
        before, after = self._pair()
        stray = json.loads(json.dumps(before["events"][0]))
        stray.update(event_id="evt_" + "e" * 32, stream_id="strm_" + "e" * 32, event_type="decision.recorded")
        after["events"].append(stray)
        self.assertIn("update-event-type-not-allowed",
                      _codes(m.validate_update(after, preserved=[before], previous=before)))

    def test_historical_handoff_completion_appends_one_exact_successor(self):
        before, after = self._historical_handoff_pair()
        report = m.validate_update(after, preserved=[before], previous=before)
        self.assertTrue(report.ok, report.violations)

        changed_prefix = copy.deepcopy(after)
        changed_prefix["routes"][0]["route_hash"] = _sha(9)
        self.assertIn("update-earlier-routes-changed",
                      _codes(m.validate_update(changed_prefix, preserved=[before], previous=before)))

        extra_route = copy.deepcopy(after)
        extra_route["routes"].append(copy.deepcopy(after["routes"][-1]))
        self.assertIn("update-historical-completion-shape-invalid",
                      _codes(m.validate_update(extra_route, preserved=[before], previous=before)))

        wrong_event = copy.deepcopy(after)
        wrong_event["events"][-1]["payload"]["route_hash"] = _sha(10)
        self.assertIn("update-historical-completion-event-invalid",
                      _codes(m.validate_update(wrong_event, preserved=[before], previous=before)))

    def test_historical_handoff_completion_reuses_an_exact_terminal_prefix(self):
        before, completed_a = self._historical_handoff_pair()
        allocator = idm.IdAllocator()
        terminal_event = copy.deepcopy(completed_a["events"][-1])
        terminal_route = copy.deepcopy(completed_a["routes"][-1])

        prefix = copy.deepcopy(before)
        prefix["manifest_revision_id"] = allocator.allocate("manifest_revision")
        terminal_event["provenance"]["source_revision_id"] = prefix["manifest_revision_id"]
        prefix["routes"].append(terminal_route)
        prefix["events"].append(terminal_event)

        completed_b = copy.deepcopy(prefix)
        completed_b["manifest_revision_id"] = allocator.allocate("manifest_revision")
        completed_b["cycle"]["state"] = "completed"
        cycle_provenance = copy.deepcopy(terminal_event["provenance"])
        cycle_provenance["source_revision_id"] = completed_b["manifest_revision_id"]
        completed_b["events"].append({
            "event_id": allocator.allocate("event"),
            "stream_id": allocator.allocate("stream"),
            "stream_sequence": 1,
            "event_type": "cycle.completed",
            "target_id": completed_b["cycle"]["cycle_id"],
            "actor": {"kind": "producer", "id": completed_b["producer"]["producer_id"]},
            "recorded_at": "2026-08-11T00:03:00Z",
            "provenance": cycle_provenance,
            "evidence_ids": [],
            "payload": {},
        })
        self.assertTrue(m.validate_update(
            completed_b, preserved=[prefix], previous=prefix).ok)

        changed_route = copy.deepcopy(completed_b)
        changed_route["routes"][-1]["terminal_marker"] = _sha(11)
        self.assertIn("update-earlier-routes-changed",
                      _codes(m.validate_update(changed_route, preserved=[prefix], previous=prefix)))

        changed_event = copy.deepcopy(completed_b)
        changed_event["events"][len(prefix["events"]) - 1]["payload"]["route_hash"] = _sha(12)
        self.assertIn("update-earlier-events-changed",
                      _codes(m.validate_update(changed_event, preserved=[prefix], previous=prefix)))

        stray_terminal = copy.deepcopy(completed_b)
        duplicate_terminal = copy.deepcopy(terminal_event)
        duplicate_terminal["event_id"] = allocator.allocate("event")
        duplicate_terminal["stream_id"] = allocator.allocate("stream")
        stray_terminal["events"].append(duplicate_terminal)
        self.assertIn("update-historical-completion-shape-invalid",
                      _codes(m.validate_update(stray_terminal, preserved=[prefix], previous=prefix)))

        duplicate_completion = copy.deepcopy(completed_b)
        duplicate_cycle_event = copy.deepcopy(completed_b["events"][-1])
        duplicate_cycle_event["event_id"] = allocator.allocate("event")
        duplicate_cycle_event["stream_id"] = allocator.allocate("stream")
        duplicate_completion["events"].append(duplicate_cycle_event)
        self.assertIn("update-historical-completion-shape-invalid",
                      _codes(m.validate_update(duplicate_completion, preserved=[prefix], previous=prefix)))


class CampaignSupersededFoldTest(unittest.TestCase):
    def test_superseded_is_terminal_from_active_or_satisfied(self):
        transition = {"event_type": "campaign.superseded", "actor": {"kind": "producer"}}
        self.assertEqual(m.fold_campaign_closure([transition]).state, "superseded")
        self.assertIsNotNone(m.fold_campaign_closure([transition, transition]).error)
        satisfied = {"event_type": "campaign.satisfied", "actor": {"kind": "producer"}, "event_id": "old"}
        self.assertEqual(m.fold_campaign_closure([satisfied, transition]).state, "superseded")
        reopened = {"event_type": "campaign.reopened", "actor": {"kind": "producer"}, "payload": {"reopens_event_id": "old"}}
        self.assertIsNotNone(m.fold_campaign_closure([transition, reopened]).error)


class TopStreamTest(unittest.TestCase):
    """`iter_top_stream` answers what `json.loads` answers, chunk boundaries included."""

    @staticmethod
    def _collect(data: bytes):
        document = json.loads(data)
        arrays = [k for k, v in document.items() if isinstance(v, list)]
        got = {k: ([] if k in arrays else None) for k in document}
        for key, value, is_element in m.iter_top_stream(
                io.BytesIO(data), array_names=arrays, capture_all=True):
            if is_element:
                got[key].append(value)
            else:
                got[key] = value
        return got

    def test_matches_json_loads_including_empty_arrays(self):
        for text in (
            '{"shared_references":[],"shared_reference_revisions":[],"events":[],"schema_version":2}',
            '{"a":[1,2.5e3,true,null,{"x":"y"}],"b":{"c":[]},"n":-12,"s":"\\u00e9"}',
            '{"nested":{"list":[[]],"empty":{}}}',
        ):
            with self.subTest(text=text[:40]):
                self.assertEqual(self._collect(text.encode()), json.loads(text))

    def test_number_token_crossing_the_chunk_boundary(self):
        def placed(template, token, start):
            head = template.replace("PAD", "").index(token)
            return template.replace("PAD", "p" * (start - head)).encode()

        cases = []
        for start in (65533, 65534, 65535, 65536, 65537):
            cases.append((f"int@{start}", placed('{"pad":"PAD","n":12345}', "12345", start)))
        for start in (65534, 65535, 65536):
            cases.append((f"exp@{start}", placed('{"pad":"PAD","n":1e5}', "1e5", start)))
            cases.append((f"expsign@{start}", placed('{"pad":"PAD","n":1e+5}', "1e+5", start)))
            cases.append((f"dec@{start}", placed('{"pad":"PAD","n":1.2345}', "1.2345", start)))
            cases.append((f"arr@{start}", placed('{"pad":"PAD","a":[12345]}', "12345", start)))
            cases.append((f"arr2@{start}", placed('{"a":["PAD",12345]}', "12345", start)))
        for label, data in cases:
            with self.subTest(label=label):
                self.assertEqual(self._collect(data), json.loads(data))

    def test_trailing_data_after_the_object_is_rejected(self):
        for text in ('{"a":1}xyz', '{} x'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                list(m.iter_top_stream(io.BytesIO(text.encode()), capture_all=True))
        for text in ('{"a":1}  \n ', '{}'):
            with self.subTest(text=text):
                self._collect(text.encode())  # blanks after } are fine


if __name__ == "__main__":
    unittest.main(verbosity=2)
