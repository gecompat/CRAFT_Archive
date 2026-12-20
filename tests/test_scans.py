"""Synthetic page grouping and access decisions with no scanner or file access."""

import unittest

from craft_archive.scans import Page, ScanBatch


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
