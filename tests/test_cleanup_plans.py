import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.exact_dupes import build_exact_dupe_plan
from src.type_sort import build_loose_root_plan


def enriched(**kw):
    base = {"category": "01_Photos_Images", "is_root_loose": False, "is_owned": True,
            "id": "x", "name": "x.jpg", "path": "x.jpg", "size_int": 10}
    base.update(kw)
    return base


class TestLooseRootPlan(unittest.TestCase):
    def test_only_owned_loose(self):
        rows_in = [
            enriched(id="1", name="a.jpg", path="a.jpg", is_root_loose=True),
            enriched(id="2", name="b.pdf", path="b.pdf", is_root_loose=True, is_owned=False,
                     category="04_Documents_PDFs"),
            enriched(id="3", name="c.jpg", path="Photos/c.jpg", is_root_loose=False),
        ]
        rows = build_loose_root_plan(rows_in)
        self.assertEqual([r["file_id"] for r in rows], ["1"])
        self.assertEqual(rows[0]["target_folder"], "01_Photos_Images")
        self.assertEqual(rows[0]["action"], "move_proposed")


class TestExactDupePlan(unittest.TestCase):
    def test_keeper_excluded_other_owned_excluded(self):
        rows_in = [
            enriched(id="k", name="dup.pdf", path="A/dup.pdf", size_int=100,
                     category="04_Documents_PDFs", **{"size": "100", "md5Checksum": "m1",
                     "createdTime": "2024-01-01T00:00:00Z"}),
            enriched(id="d", name="dup.pdf", path="B/dup.pdf", size_int=100,
                     category="04_Documents_PDFs", **{"size": "100", "md5Checksum": "m1",
                     "createdTime": "2025-01-01T00:00:00Z"}),
            enriched(id="s", name="dup.pdf", path="C/dup.pdf", size_int=100, is_owned=False,
                     category="04_Documents_PDFs", **{"size": "100", "md5Checksum": "m1",
                     "createdTime": "2023-01-01T00:00:00Z"}),
        ]
        rows, groups = build_exact_dupe_plan(rows_in)
        self.assertEqual(len(groups), 1)
        self.assertEqual([r["file_id"] for r in rows], ["d"])
        self.assertEqual(rows[0]["keeper_file_id"], "k")
        self.assertEqual(rows[0]["target_type"], "file")


if __name__ == "__main__":
    unittest.main()
