#!/usr/bin/env python3
"""Assert the five split suites collect each original test identity once."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from collections import Counter
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SUITES = (
    "review_batch_revision.test.py",
    "review_batch_revision_resume.test.py",
    "review_batch_revision_replacement.test.py",
    "review_batch_revision_document.test.py",
    "review_batch_revision_mixed.test.py",
)
EXPECTED = Counter({
    "test_two_pass_revision_inline_next_generation_and_cap_replay": 1,
    "test_foreign_registry_cannot_override_the_sealed_jobs": 1,
    "test_logical_budget_and_physical_generation_selection": 1,
    "test_one_started_one_missing_admitted_resume": 1,
    "test_both_zero_admitted_resume": 1,
    "test_closure_capped_peer_pending_sibling": 1,
    "test_live_peer_preserved_and_unknown_unsettled_refused": 1,
    "test_death_partial_replacement_then_revision_and_cap_replay": 1,
    "test_revision_while_a_gap_waits_opens_both_legs_on_the_new_input": 1,
    "test_review_group_continues_once_then_stops_at_the_verdictless_bound": 1,
    "test_an_owner_completed_leg_leaves_the_same_start_only_its_blocking_peer": 3,
    "test_an_owner_completed_leg_beside_a_passed_peer_ends_the_group": 2,
    "test_a_solo_group_restarts_only_the_leg_without_a_verdict": 1,
    "test_an_owner_completed_leg_resumes_the_peer_its_own_batch_never_started": 1,
    "test_r2_unknown_deferred_and_verdictless_bound_are_atomic": 1,
    "test_mixed_pass_fail_revision_through_public_batch": 1,
    "test_mixed_one_sided_supersession_through_public_batch": 1,
    "test_one_sided_revision_uses_canonical_writer_and_reader": 1,
    "test_terminal_no_start_reuses_group_start_for_the_exact_gap": 1,
    "test_a_real_group_gap_puts_its_start_before_the_inspection": 1,
    "test_a_plan_review_gap_with_nothing_changed_resumes_only_the_gap": 1,
    "test_a_plan_changed_without_a_revision_ends_in_the_integrity_refusal_then_revise_opens_both": 1,
    "test_a_plan_revision_while_a_gap_waits_opens_both_legs_on_the_new_plan": 1,
    "test_both_plan_reviews_passed_then_unrevised_plan_change_names_revise": 1,
    "test_a_file_added_changed_or_removed_after_both_verify_passes_is_named": 1,
    "test_a_card_changed_after_both_verify_passes_names_the_stage_that_writes_cards": 1,
    "test_current_owner_closure_peer_precedes_round_admission": 1,
    "test_replacement_owner_starts_only_primary_and_preserves_original_fail_peer": 1,
    "test_a_dead_primary_beside_a_current_owner_closure_keeps_the_design_binding_refusal": 1,
    "test_a_group_lost_to_a_code_change_opens_a_new_round_on_the_current_code": 1,
})


def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


class ReviewBatchRevisionCollectionTest(unittest.TestCase):
    def test_split_methods_are_collected_once_without_inheritance(self):
        observed = Counter()
        for index, filename in enumerate(SUITES):
            path = ROOT / "utilities" / filename
            spec = importlib.util.spec_from_file_location(f"revision_split_{index}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            suite = unittest.defaultTestLoader.loadTestsFromModule(module)
            observed.update(test._testMethodName for test in _flatten(suite))
        self.assertEqual(observed, EXPECTED)
        from review_batch_revision_fixture import (RevisionBatchFixture, AdmissionSelectionFixture,
                                                   CurrentDesignPeerSelectionTest, DocumentReviewBatchFixture,
                                                   ResearchReviewBatchFixture, SoloReviewBatchFixture,
                                                   DesignReviewBatchFixture)
        self.assertEqual(unittest.defaultTestLoader.getTestCaseNames(RevisionBatchFixture), [])
        self.assertEqual(unittest.defaultTestLoader.getTestCaseNames(AdmissionSelectionFixture), [])
        self.assertEqual(unittest.defaultTestLoader.getTestCaseNames(CurrentDesignPeerSelectionTest), [])
        self.assertEqual(unittest.defaultTestLoader.getTestCaseNames(DocumentReviewBatchFixture), [])
        self.assertEqual(unittest.defaultTestLoader.getTestCaseNames(ResearchReviewBatchFixture), [])
        self.assertEqual(unittest.defaultTestLoader.getTestCaseNames(SoloReviewBatchFixture), [])
        self.assertEqual(unittest.defaultTestLoader.getTestCaseNames(DesignReviewBatchFixture), [])


if __name__ == "__main__":
    unittest.main()
