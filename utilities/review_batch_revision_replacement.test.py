#!/usr/bin/env python3
"""One semantic slice of the review batch revision lifecycle."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import unittest
from review_batch_revision_fixture import RevisionBatchFixture, DocumentReviewBatchFixture, AdmissionSelectionFixture

class RevisionBatchCLI(RevisionBatchFixture):
    def test_death_partial_replacement_then_revision_and_cap_replay(self):
        self._case_test_death_partial_replacement_then_revision_and_cap_replay()

    def test_revision_while_a_gap_waits_opens_both_legs_on_the_new_input(self):
        self._case_test_revision_while_a_gap_waits_opens_both_legs_on_the_new_input()

    def test_review_group_continues_once_then_stops_at_the_verdictless_bound(self):
        self._case_test_review_group_continues_once_then_stops_at_the_verdictless_bound()

    def test_r2_unknown_deferred_and_verdictless_bound_are_atomic(self):
        self._case_test_r2_unknown_deferred_and_verdictless_bound_are_atomic()

    def test_terminal_no_start_reuses_group_start_for_the_exact_gap(self):
        self._case_test_terminal_no_start_reuses_group_start_for_the_exact_gap()

    def test_a_real_group_gap_puts_its_start_before_the_inspection(self):
        self._case_test_a_real_group_gap_puts_its_start_before_the_inspection()

class DocumentReviewBatchCLI(DocumentReviewBatchFixture):
    def test_a_plan_review_gap_with_nothing_changed_resumes_only_the_gap(self):
        self._case_test_a_plan_review_gap_with_nothing_changed_resumes_only_the_gap()

    def test_a_plan_changed_without_a_revision_ends_in_the_integrity_refusal_then_revise_opens_both(self):
        self._case_test_a_plan_changed_without_a_revision_ends_in_the_integrity_refusal_then_revise_opens_both()

    def test_both_plan_reviews_passed_then_unrevised_plan_change_names_revise(self):
        self._case_test_both_plan_reviews_passed_then_unrevised_plan_change_names_revise()

    def test_a_plan_revision_while_a_gap_waits_opens_both_legs_on_the_new_plan(self):
        self._case_test_a_plan_revision_while_a_gap_waits_opens_both_legs_on_the_new_plan()


if __name__ == "__main__":
    unittest.main()
