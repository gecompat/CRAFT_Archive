"""Verify the documented example and cleanup on success and interruption."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4


class DemoTests(unittest.TestCase):
    def test_command(self):
        output = StringIO()
        with redirect_stdout(output):
            runpy.run_module("craft_archive.demo", run_name="__main__")
        self.assertEqual(json.loads(output.getvalue()), {
            "letters": 2, "visible_pages": 2, "copy": "copied", "retry": "confirmed",
            "original_preserved": True,
        })

    def test_interruption_removes_only_the_disposable_exercise(self):
        from craft_archive import demo

        with TemporaryDirectory(prefix=f"archive-interrupt-{uuid4().hex}-") as directory:
            root = Path(directory)
            marker = root / "other.txt"
            marker.write_bytes(b"untouched")
            with patch.object(demo, "TemporaryDirectory",
                              side_effect=lambda **kw: TemporaryDirectory(dir=root, **kw)), \
                    patch.object(demo.Intake, "execute", side_effect=RuntimeError):
                with self.assertRaises(RuntimeError):
                    demo.run()
            self.assertEqual(list(root.iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b"untouched")
