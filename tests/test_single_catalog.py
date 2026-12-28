"""Register fictional single-file placements using real transfer journals and SQLite."""

from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from craft_archive import transfer
from craft_archive.catalog import Catalog, CatalogError, PageReference, Provenance
from craft_archive.diagnostics import ArchiveUnavailable
from craft_archive.intake import Assignment, Intake


class SingleCatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name).resolve()
        self.root, self.source, self.journal = (home / name for name in ("archive", "source", "journal"))
        for directory in (self.root, self.source, self.journal):
            directory.mkdir(mode=0o700)
        self.database = home / "catalog.sqlite"
        self.rights = {"register", "read", "provenance", "compare"}
        self.approved_read_source = "approved"
        self.actor = "synthetic-operator"
        self.content = b"fictional retained pages"
        self.digest = sha256(self.content).hexdigest()

    def authorize(self, actor, actions, occurrences):
        return (actor == self.actor and set(actions) <= self.rights
                and ("read" not in actions
                     or all(item.provenance.source == self.approved_read_source for item in occurrences)))

    def catalog(self, *, read_only=False):
        return Catalog(self.database, self.root, authorize=self.authorize, read_only=read_only)

    def transfer(self, name):
        source, target = self.source / (name + ".pdf"), self.root / (name + ".pdf")
        source.write_bytes(self.content)
        item = Assignment(name, source, "approved-rule", self.digest,
                          action="archive", targets=(target,), keep_source=True)
        approved = None
        intake = Intake(lambda key: item if key == item.key else None,
                        lambda actor, _, actions: actor == self.actor and actions in (("inspect",), ("inspect", "copy")),
                        approved_archive=lambda actor, identifier: approved
                        if actor == self.actor and identifier == approved.approval_id else None)
        approved = intake.prepare(self.actor, intake.observe(self.actor, item.key), self.journal)
        return intake, approved

    def files(self):
        return {file: (transfer._single(file), file.read_bytes())
                for directory in (self.root, self.source, self.journal) for file in directory.iterdir()}

    def rows(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT key, job FROM occurrences ORDER BY key").fetchall()

    def register(self, catalog, confirmation, *, key="placement", source="approved", confirm_only=False,
                 before_commit=lambda: True, pages=(1, 2)):
        return catalog.register_confirmed_archive(
            self.actor, confirmation, key=key, provenance=Provenance(source, self.digest, pages),
            year="2025", supplier="synthetic", before_commit=before_commit, confirm_only=confirm_only)

    def test_commit_uncertainty_can_be_confirmed_and_read_rights_remain_separate(self):
        intake, preview = self.transfer("held")
        placed = intake.execute(self.actor, preview)
        self.assertEqual(placed.status, "retained")
        files = self.files()

        @contextmanager
        def lose_confirmation():
            with intake.confirmed_archive(self.actor, preview.approval_id) as result:
                yield result
            raise PermissionError("synthetic delivery error after commit")

        with self.catalog() as catalog:
            def at_commit():
                self.assertTrue(catalog._db.in_transaction)
                self.assertEqual(self.rows(), [])
                lock = transfer._journal(preview.transfer).with_suffix(".lock")
                with self.assertRaises(transfer.CopyError), transfer._file_lock(lock, create=False):
                    self.fail("commit lost the original transfer lock")
                return True

            with self.assertRaises(CatalogError):
                self.register(catalog, lose_confirmation(), before_commit=at_commit)
        self.assertEqual(self.rows(), [("placement", placed.operation_id)])
        catalog_before = self.database.stat().st_ino, self.database.read_bytes()
        with self.catalog(read_only=True) as catalog:
            result = self.register(catalog, intake.confirmed_archive(self.actor, preview.approval_id), confirm_only=True)
            page = PageReference(result.key, result.revision, 2)
            self.assertEqual(catalog.origins(self.actor, page), Provenance("approved", self.digest, (2,)))
            self.rights = {"register"}
            with self.assertRaises(ArchiveUnavailable):
                self.register(catalog, intake.confirmed_archive(self.actor, preview.approval_id), confirm_only=True)
            with self.assertRaises(ArchiveUnavailable):
                catalog.resolve(self.actor, page)
            self.rights = {"read"}
            self.assertEqual(catalog.resolve(self.actor, page), placed.placement.path)
            with self.assertRaises(ArchiveUnavailable):
                self.register(catalog, intake.confirmed_archive(self.actor, preview.approval_id), confirm_only=True)
            with self.assertRaises(ArchiveUnavailable):
                catalog.origins(self.actor, page)
        self.assertEqual((self.database.stat().st_ino, self.database.read_bytes()), catalog_before)
        self.rights = {"register"}
        with self.catalog() as catalog:
            replay = self.register(catalog, intake.confirmed_archive(self.actor, preview.approval_id))
        self.assertEqual(replay, result)
        self.assertEqual(self.rows(), [("placement", placed.operation_id)])
        self.assertEqual(self.files(), files)

    def test_partial_transfer_and_equal_bytes_replacement_cannot_be_registered(self):
        started, preview = self.transfer("partial")
        with patch.object(transfer, "_publish", side_effect=OSError("interrupted publication")):
            self.assertEqual(started.execute(self.actor, preview).status, "review")
        self.assertEqual(transfer._record(preview.transfer)["phase"], "prepared")

        replaced, second = self.transfer("replaced")
        result = replaced.execute(self.actor, second)
        replacement = result.placement.path.with_suffix(".replacement")
        replacement.write_bytes(self.content)
        replacement.replace(result.placement.path)
        self.assertNotEqual(transfer._single(result.placement.path)[:2], result.placement.stamp[:2])

        before = self.files()
        with self.catalog() as catalog:
            for intake, approval in ((started, preview.approval_id), (replaced, second.approval_id)):
                for readback in (False, True):
                    with self.assertRaises(ArchiveUnavailable):
                        self.register(catalog, intake.confirmed_archive(self.actor, approval), confirm_only=readback)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.files(), before)

    def test_foreign_key_is_neutral_and_the_completed_copy_is_preserved(self):
        other, foreign = self.transfer("foreign")
        original = other.execute(self.actor, foreign)
        intake, preview = self.transfer("candidate")
        intake.execute(self.actor, preview)
        before = self.files()
        with self.catalog() as catalog:
            self.register(catalog, other.confirmed_archive(self.actor, foreign.approval_id), source="foreign")
            with self.assertRaises(ArchiveUnavailable) as collision:
                self.register(catalog, intake.confirmed_archive(self.actor, preview.approval_id))
            with self.assertRaises(ArchiveUnavailable) as absent:
                self.register(catalog, intake.confirmed_archive(self.actor, preview.approval_id),
                              key="missing", confirm_only=True)
            self.assertEqual(str(collision.exception), str(absent.exception))
        self.assertEqual(self.rows(), [("placement", original.operation_id)])
        self.assertEqual(self.files(), before)

    def test_equal_bytes_share_content_only_on_an_authorized_first_registration(self):
        for compare in (False, True):
            with self.subTest(compare=compare):
                suffix = "shared" if compare else "separate"
                self.database = self.database.with_name(suffix + ".sqlite")
                self.rights = {"register", "read", "provenance"}
                if compare:
                    self.rights.add("compare")
                first, first_preview = self.transfer(suffix + "-first")
                second, second_preview = self.transfer(suffix + "-second")
                for intake, preview in ((first, first_preview), (second, second_preview)):
                    self.assertEqual(intake.execute(self.actor, preview).status, "retained")
                files = self.files()

                def groups():
                    # Group IDs are private evidence and never returned by the API.
                    with closing(sqlite3.connect(self.database)) as db:
                        return dict(db.execute("SELECT key, content FROM occurrences"))

                with self.catalog() as catalog:
                    first_entry = self.register(catalog, first.confirmed_archive(self.actor, first_preview.approval_id),
                                                key="first", source="approved")
                    second_entry = self.register(
                        catalog, second.confirmed_archive(self.actor, second_preview.approval_id),
                        key="second", source="other")
                    self.assertNotEqual(first_entry.path, second_entry.path)
                    self.assertEqual(catalog.inventory(self.actor, ("first", "second")), (first_entry,))
                    with self.assertRaises(ArchiveUnavailable):
                        catalog.resolve(self.actor, PageReference("second", self.digest, 1))
                    self.approved_read_source = "other"
                    self.assertEqual(catalog.inventory(self.actor, ("first", "second")), (second_entry,))
                    original = groups()
                    self.assertEqual(original.keys(), {"first", "second"})
                    self.assertEqual(original["first"] == original["second"], compare)

                    # Even a newly available compare grant cannot regroup a replay.
                    self.rights.add("compare")
                    with patch.object(catalog, "_matching_groups", side_effect=AssertionError("unexpected comparison")):
                        retry = self.register(
                            catalog, second.confirmed_archive(self.actor, second_preview.approval_id),
                            key="second", source="other")
                    self.assertEqual(retry, second_entry)
                self.assertEqual(groups(), original)
                with self.catalog(read_only=True) as catalog:
                    with patch.object(catalog, "_matching_groups", side_effect=AssertionError("unexpected comparison")):
                        observed = self.register(
                            catalog, second.confirmed_archive(self.actor, second_preview.approval_id),
                            key="second", source="other", confirm_only=True)
                    self.assertEqual(observed, second_entry)
                self.assertEqual(groups(), original)
                self.assertEqual(self.files(), files)
                self.approved_read_source = "approved"

    def test_registration_revocation_after_transfer_recheck_rolls_back(self):
        intake, preview = self.transfer("revoked")
        intake.execute(self.actor, preview)
        before = self.files()

        @contextmanager
        def revoke_at_recheck():
            with intake.confirmed_archive(self.actor, preview.approval_id) as (result, recheck):
                def checked():
                    self.assertIs(recheck(), True)
                    self.rights.remove("register")
                    return True

                yield result, checked

        with self.catalog() as catalog:
            with self.assertRaises(ArchiveUnavailable):
                self.register(catalog, revoke_at_recheck())
            self.rights.add("register")
            for commit in (lambda: False, lambda: 1):
                with self.assertRaises(ArchiveUnavailable):
                    self.register(catalog, intake.confirmed_archive(self.actor, preview.approval_id),
                                  before_commit=commit)
            with self.assertRaises(ArchiveUnavailable):
                self.register(catalog, intake.confirmed_archive(self.actor, preview.approval_id), pages=(2, 1))
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.files(), before)
