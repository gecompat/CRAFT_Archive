from unittest import TestCase
from craft_archive.book_preview import preview_books
from craft_archive.diagnostics import ArchiveUnavailable, DiagnosticBuffer


class PreviewTests(TestCase):
    def setUp(self):
        self.items = (("a", "1"*64), ("b", "2"*64))
        self.config = dict(authorize=frozenset,
                           read=lambda key, rev: ("Demo.pdf", dict(id=key)),
                           classify=lambda x: dict(id=x["id"], thema="A01",
                                                   pfad="Demo/Topic", status="Review"),
                           catalog={"A01": "Demo/Topic"})

    def test_preview_collisions(self):
        proposals = preview_books(self.items, **self.config)
        self.assertEqual(len(proposals), 2)
        self.assertTrue(all(x.collision and not hasattr(x, "move") for x in proposals))

    def test_grant_withdrawal(self):
        self.assertTrue(preview_books(self.items, **self.config))
        self.config.update(authorize=lambda _: frozenset(), read=lambda *_: self.fail())
        self.assertFalse(preview_books(self.items, **self.config))

    def test_revision_and_manual_binding(self):
        self.config["authorize"] = lambda _: frozenset({("b", "1"*64)})
        with self.assertRaises(ArchiveUnavailable):
            preview_books(self.items, **self.config)
        self.config.update(authorize=frozenset, read=lambda k, _: ("Demo.pdf", dict(id=k, manuell=True)))
        self.assertFalse(preview_books(self.items, **self.config))

    def test_unsafe_input(self):
        for name in ("../demo.pdf", "C:Demo.pdf", "NUL.pdf", "demo.pdf.", "demo\\test.pdf"):
            self.config["read"] = lambda k, _: (name, dict(id=k))
            with self.assertRaises(ArchiveUnavailable):
                preview_books(self.items, **self.config)

    def test_errors_are_atomic(self):
        def read(k, _):
            if k == "b":
                raise ValueError("private detail")
            return "Demo.pdf", dict(id=k)
        self.config.update(read=read)
        diagnostic = DiagnosticBuffer(authorize=lambda actor, reference: actor == "operator")
        with self.assertRaises(ArchiveUnavailable) as raised:
            preview_books(self.items, diagnostics=diagnostic, **self.config)
        self.assertNotIn("private detail", str(raised.exception))
        ref = raised.exception.notice.reference
        self.assertIsNone(diagnostic.read("stranger", ref))
        self.assertEqual(diagnostic.read("operator", ref).operation, "preview_books")
        with self.assertRaises(ArchiveUnavailable) as denied:
            preview_books(self.items, diagnostics=object(), **self.config)
        self.assertIsNone(denied.exception.notice.reference)
