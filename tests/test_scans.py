"""Synthetic page grouping and access decisions with no scanner or file access."""

import unittest

from craft_archive.scans import Page, ScanBatch, SheetEvidence, SheetReview


def page(n, **hints):
    return Page("bundle", n, "v1", 10, **hints)


class ReviewTests(unittest.TestCase):
    def batch(self, front, back=(), **options):
        return ScanBatch(front, back, authorize=lambda *_: True, **options)

    def test_reverse_and_forward_simplex(self):
        for reverse, backs in ((True, [6, 4, 2]), (False, [2, 4, 6])):
            with self.subTest(reverse=reverse):
                scan = self.batch([page(1), page(3), page(5)], [page(i) for i in backs],
                                  reverse_backs=reverse)
                self.assertEqual(scan.issues, ())
                self.assertEqual(scan.order, (1, 6, 2, 5, 3, 4) if reverse else (1, 4, 2, 5, 3, 6))
                rev = scan.assign({"a": scan.order})
                self.assertEqual(scan.origins("reviewer", "a", rev), tuple(page(i) for i in range(1, 7)))

    def test_two_files_and_nonconsecutive_scanner_hints(self):
        first = Page("front", 1, "v1", 7, sequence=1)
        next_page = Page("second", 1, "v2", 9, sequence=3)
        scan = self.batch([first, next_page])
        self.assertIn(("sequence", 2), scan.issues)
        self.assertRaises(ValueError, scan.assign, {"a": scan.order})
        rev = scan.assign({"a": scan.order}, resolved=True)
        self.assertEqual(scan.origins("reviewer", "a", rev), (first, next_page))

    def test_known_missing_side_unbalanced_pass_and_physical_gap(self):
        scan = self.batch([page(1), page(3), page(5)], [page(6), None, page(2)])
        self.assertEqual(scan.order, (1, 5, 2, None, 3, 4))
        self.assertIn(("gap", 4), scan.issues)
        self.assertRaises(ValueError, scan.assign, {"a": scan.order}, resolved=True)
        self.assertIn(("gap", 4), self.batch([page(1), page(3)], [page(2)]).issues)
        self.assertIn(("gap", 2), self.batch([page(1), page(3)]).issues)

    def test_review_issues_and_explicit_exclusions(self):
        scan = self.batch([page(1, rotation=90), page(3, uncertain=True)],
                          [page(4, foreign=True), page(2, blank=True)])
        self.assertEqual(scan.issues, (("rotation", 1), ("blank", 2),
                                       ("uncertain", 3), ("foreign", 4)))
        groups = {"a": [1, 2]}
        self.assertRaises(ValueError, scan.assign, groups, exclude=[3, 4])
        self.assertRaises(ValueError, scan.assign, groups, exclude=[3], resolved=True)
        rev = scan.assign(groups, exclude=[3, 4], rotations={1: 270}, resolved=True)
        self.assertEqual(scan.view("reader", "a", rev)[0], {"page": 1, "rotation": 270})
        self.assertEqual(scan.origins("reviewer", "a", rev)[0].rotation, 90)
        rev = scan.assign({"a": [1, 4, 2], "b": [3]}, resolved=True)
        self.assertTrue(scan.origins("reviewer", "b", rev)[0].foreign)
        self.assertTrue(scan.origins("reviewer", "a", rev)[1].blank)

    def test_duplicate_identity_and_revision_are_never_shared(self):
        for second in (page(1), Page("bundle", 2, "v2", 12)):
            scan = self.batch([page(1), second])
            self.assertTrue(scan.issues)
            self.assertRaises(ValueError, scan.assign, {"a": [1], "b": [2]}, resolved=True)
            scan.assign({"a": [1]}, exclude=[2], resolved=True)
        scan = self.batch([page(1, fingerprint="same"), page(2, fingerprint="same")])
        self.assertIn(("duplicate", 2), scan.issues)
        self.assertRaises(ValueError, scan.assign, {"a": [1, 2]})
        self.assertEqual(scan.assign({"a": [1, 2]}, resolved=True), 1)

    def test_reorder_split_reassign_and_undo_preserve_originals(self):
        pages = [page(1), page(2), page(3)]
        scan = self.batch(pages)
        pages.clear()
        group = [1, 2, 3]
        scan.assign({"a": group})
        group.reverse()
        scan.assign({"a": [3, 2], "b": [1]}, rotations={2: 180})
        scan.assign({"b": [2, 1], "a": [3]}, rotations={2: 0})
        rev = scan.undo()
        self.assertEqual(rev, 4)
        self.assertEqual(scan.origins("reviewer", "a", rev), (page(3), page(2)))
        self.assertEqual(scan.view("reader", "a", rev)[1]["rotation"], 180)
        rev = scan.undo()
        self.assertEqual(scan.origins("reviewer", "a", rev), (page(1), page(2), page(3)))
        self.assertRaises(PermissionError, scan.view, "reader", "b", rev)

    def test_reject_paths_and_invalid_assignments_without_advancing(self):
        for name in ("", "folder/file", r"folder\file", "file:stream", "../x"):
            self.assertRaises(ValueError, Page, name, 1, "v1", 10)
        for hints in (dict(rotation=1), dict(blank=1), dict(sequence=True), dict(uncertain=None)):
            self.assertRaises(ValueError, page, 1, **hints)
        scan = self.batch([page(1), page(2)])
        for group in ([], [1, 1], [1, True], [0, 1], [1, 3], [1]):
            self.assertRaises(ValueError, scan.assign, {"a": group})
        self.assertRaises(ValueError, scan.assign, {"a": [1, 2]}, rotations={1: 45})
        self.assertRaises(ValueError, scan.assign, {"a": [1]}, exclude=[1], resolved=True)
        self.assertEqual(scan.revision, 0)
        self.assertRaises(ValueError, scan.undo)


class SheetReviewTests(unittest.TestCase):
    def batch(self, front, back=(), **options):
        return ScanBatch(front, back, authorize=lambda *_: True, **options)

    def test_duplex_counts_blank_back_and_excludes_confirmed_separator(self):
        front = [page(n) for n in (1, 3, 5, 7)]
        back = [page(n, blank=n in (2, 4)) for n in (8, 6, 4, 2)]
        for order, separator in ((3, None), (None, 3), (3, 3), (None, None)):
            for reverse, inbound, separator_pages in ((True, back, (1, 8)),
                                                      (False, list(reversed(back)), (1, 5))):
                with self.subTest(order=order, separator=separator, reverse=reverse):
                    old = self.batch(front, inbound, reverse_backs=reverse)
                    evidence = SheetEvidence(order, separator, separator_pages)
                    scan = self.batch(front, inbound, reverse_backs=reverse, sheet_evidence=evidence)
                    self.assertIsNone(old.sheet_review)
                    self.assertEqual(scan.sheet_review, SheetReview(order, separator, 3, ()))
                    self.assertEqual(scan.order, old.order)
                    self.assertEqual(scan.issues, old.issues)
                    self.assertIn(("blank", 4), scan.issues)
                    self.assertEqual(scan.revision, 0)
                    revision = scan.assign({"letter": scan.order[2:]},
                                           exclude=scan.order[:2], resolved=True)
                    self.assertEqual(scan.view("reader", "letter", revision)[0],
                                     {"page": 1, "rotation": 0})
                    self.assertEqual(scan.origins("operator", "letter", revision),
                                     tuple(page(n, blank=n == 4) for n in range(3, 9)))

    def test_simplex_counts_separators_and_keeps_mismatch_at_batch_level(self):
        front = [page(n) for n in (1, 2, 3, 4)]
        for expected, issues in ((3, ()), (4, (("below_expectation", None),)),
                                 (2, (("above_expectation", None),))):
            with self.subTest(expected=expected):
                scan = self.batch(front, sheet_evidence=SheetEvidence(expected, separator_pages=(2,)))
                self.assertEqual(scan.sheet_review, SheetReview(expected, None, 3, issues))

    def test_conflict_retains_both_expectations_even_without_a_pairing(self):
        evidence = SheetEvidence(3, 4)
        scan = self.batch([page(1), page(2), page(3)], sheet_evidence=evidence)
        self.assertEqual(scan.sheet_review,
                         SheetReview(3, 4, 3, (("conflicting_expectations", None),)))
        scan = self.batch([page(1), page(3)], [page(2)], sheet_evidence=evidence)
        self.assertEqual(scan.sheet_review, SheetReview(3, 4, None, (
            ("unbalanced_passes", None), ("conflicting_expectations", None))))

    def test_balanced_pairs_can_still_be_short_or_have_multiple_feed(self):
        front = [page(n) for n in (1, 3, 5, 7)]
        back = [page(n) for n in (8, 6, 4, 2)]
        scan = self.batch(front, back, sheet_evidence=SheetEvidence(multiple_feed=True))
        self.assertEqual(scan.sheet_review, SheetReview(None, None, 4, (("multiple_feed", None),)))
        scan = self.batch(front, back, sheet_evidence=SheetEvidence(order_sheets=5, multiple_feed=True))
        self.assertEqual(scan.sheet_review, SheetReview(5, None, 4, (
            ("below_expectation", None), ("multiple_feed", None))))
        scan = self.batch(front, back, sheet_evidence=SheetEvidence())
        self.assertEqual(scan.sheet_review, SheetReview(None, None, 4, ()))

    def test_explicit_missing_side_and_ambiguous_pairs_are_not_blank(self):
        evidence = SheetEvidence(order_sheets=3)
        scan = self.batch([page(1), page(3), page(5)], [page(6), None, page(2)],
                          sheet_evidence=evidence)
        self.assertIsNone(scan.sheet_review.observed_sheets)
        self.assertIn(("missing_side", 4), scan.sheet_review.issues)
        self.assertNotIn(("blank", 4), scan.issues)
        scan = self.batch([page(1), page(3), page(4)], [page(2)], sheet_evidence=evidence)
        self.assertEqual(scan.sheet_review, SheetReview(3, None, None, (("unbalanced_passes", None),)))
        scan = self.batch([page(1, sequence=1), page(3, sequence=3)], [page(4), page(2)],
                          sheet_evidence=evidence)
        self.assertEqual(scan.sheet_review, SheetReview(3, None, None, (("sequence", 3),)))

    def test_declared_duplex_with_no_back_pass_is_not_simplex(self):
        front = [page(1), page(2)]
        scan = self.batch(front, sheet_evidence=SheetEvidence(2, duplex=True))
        self.assertEqual(scan.order, (1, 2))
        self.assertEqual(scan.sheet_review, SheetReview(2, None, None, (("unbalanced_passes", None),)))
        scan = self.batch(front, sheet_evidence=SheetEvidence(2, duplex=False))
        self.assertEqual(scan.sheet_review, SheetReview(2, None, 2, ()))
        scan = self.batch([page(1)], [page(2)], sheet_evidence=SheetEvidence(2, duplex=False))
        self.assertEqual(scan.sheet_review,
                         SheetReview(2, None, None, (("capture_mode_conflict", None),)))

    def test_partial_separator_claim_cannot_hide_a_document_sheet(self):
        scan = self.batch([page(1), page(3)], [page(4), page(2, blank=True)],
                          sheet_evidence=SheetEvidence(1, separator_pages=(1,)))
        self.assertEqual(scan.sheet_review,
                         SheetReview(1, None, None, (("separator_pair_conflict", 1),)))
        self.assertIn(("blank", 2), scan.issues)

    def test_repeated_observations_are_not_new_sheets(self):
        scan = self.batch([page(1), page(1)], sheet_evidence=SheetEvidence(2))
        self.assertEqual(scan.sheet_review, SheetReview(2, None, None, (("duplicate", 2),)))

    def test_rejects_untyped_evidence_and_unknown_separator_ids(self):
        for fields in ({"order_sheets": True}, {"separator_sheets": 0},
                       {"separator_pages": [1]}, {"separator_pages": (1, 1)},
                       {"separator_pages": (False,)}, {"multiple_feed": 1}, {"duplex": 1}):
            with self.subTest(fields=fields):
                self.assertRaises(ValueError, SheetEvidence, **fields)
        self.assertRaises(ValueError, self.batch, [page(1)], sheet_evidence={"order_sheets": 1})
        self.assertRaises(ValueError, self.batch, [page(1)], sheet_evidence=SheetEvidence(separator_pages=(2,)))


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.grants = set()
        self.calls = []
        self.change = None

        def authorize(*args):
            self.calls.append(args)
            if self.change:
                self.change()
            return args in self.grants

        self.scan = ScanBatch([page(1), page(2), page(3)], [], authorize=authorize)
        self.rev = self.scan.assign({"private": [1, 2], "shared": [3]})
        self.reader = ("reader", "shared", self.rev)

    def test_one_letter_in_shared_source_does_not_expose_the_rest(self):
        for action in ("preview", "search", "ocr"):
            self.grants.add((*self.reader, action))
            count = len(self.calls)
            self.assertEqual(self.scan.view(*self.reader, action), ({"page": 1, "rotation": 0},))
            self.assertEqual(self.calls[count:], [(*self.reader, action)])
            for letter in ("private", "missing"):
                with self.assertRaises(PermissionError) as error:
                    self.scan.view("reader", letter, self.rev, action)
                self.assertEqual(str(error.exception), "Unavailable.")
        self.assertRaises(PermissionError, self.scan.view, *self.reader, "origins")
        self.assertRaises(PermissionError, self.scan.origins, *self.reader)
        self.grants.add((*self.reader, "origins"))
        self.assertEqual(self.scan.origins(*self.reader), (page(3),))

    def test_correction_blocks_hits_previews_ocr_and_old_grants_even_after_undo(self):
        for action in ("preview", "search", "ocr"):
            self.grants.add((*self.reader, action))
            self.scan.view(*self.reader, action)
        current = self.scan.assign({"private": [1, 3], "shared": [2]})
        for action in ("preview", "search", "ocr"):
            self.assertRaises(PermissionError, self.scan.view, *self.reader, action)
            self.assertRaises(PermissionError, self.scan.view, "reader", "shared", current, action)
        self.assertRaises(PermissionError, self.scan.complete_ocr, *self.reader)
        restored = self.scan.undo()
        self.assertRaises(PermissionError, self.scan.view, "reader", "shared", restored)
        self.assertRaises(PermissionError, self.scan.view, *self.reader)

    def test_equal_letter_and_revision_in_different_batches_require_separate_grants(self):
        grants = {("first", *self.reader, "preview")}

        def batch(identity):
            scan = ScanBatch([page(1)], [], authorize=lambda *key: (identity, *key) in grants)
            self.assertEqual(scan.assign({"shared": [1]}), self.rev)
            return scan

        self.assertTrue(batch("first").view(*self.reader))
        self.assertRaises(PermissionError, batch("second").view, *self.reader)

    def test_ocr_cannot_cross_actor_or_letter(self):
        self.grants.add((*self.reader, "ocr"))
        self.scan.view(*self.reader, "ocr")
        for actor, letter in (("other", "shared"), ("reader", "private")):
            self.grants.add((actor, letter, self.rev, "ocr"))
            self.assertRaises(PermissionError, self.scan.complete_ocr, actor, letter, self.rev)
        self.assertIsNone(self.scan.complete_ocr(*self.reader))

    def test_denied_ocr_attempt_is_consumed_even_if_permission_returns(self):
        grant = (*self.reader, "ocr")
        self.grants.add(grant)
        self.scan.view(*grant)
        self.grants.clear()
        self.assertRaises(PermissionError, self.scan.complete_ocr, *self.reader)
        self.grants.add(grant)
        self.assertRaises(PermissionError, self.scan.complete_ocr, *self.reader)
        self.scan.view(*grant)
        self.assertIsNone(self.scan.complete_ocr(*self.reader))
        self.assertRaises(PermissionError, self.scan.complete_ocr, *self.reader)

    def test_reassignment_during_admission_blocks_completion(self):
        grant = (*self.reader, "ocr")
        self.grants.add(grant)
        self.scan.view(*grant)

        def correct():
            if len(self.calls) == 2:
                self.scan.assign({"shared": [1], "private": [2, 3]})

        self.change = correct
        self.assertRaises(PermissionError, self.scan.complete_ocr, *self.reader)
        self.assertEqual(self.scan.revision, 2)

    def test_revocation_before_new_request_and_authority_failure(self):
        self.grants.add((*self.reader, "preview"))
        self.assertTrue(self.scan.view(*self.reader))

        def revoke():
            if len(self.calls) == 2:
                self.grants.clear()

        self.change = revoke
        self.assertRaises(PermissionError, self.scan.view, *self.reader)
        self.grants.add((*self.reader, "preview"))
        self.change = lambda: 1 / 0
        self.assertRaises(PermissionError, self.scan.view, *self.reader)
