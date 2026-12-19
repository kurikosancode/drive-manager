import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.classify import load_rules
from src.inventory import analyze, build_paths

ROOT = os.path.join(os.path.dirname(__file__), "..")
CATEGORIES = load_rules(os.path.join(ROOT, "rules.yaml"))
FOLDER = "application/vnd.google-apps.folder"


def make_files():
    return [
        {"id": "root1", "name": "loose.jpg", "mimeType": "image/jpeg", "size": "10"},
        {"id": "root2", "name": "notes.pdf", "mimeType": "application/pdf", "size": "20",
         "parents": ["root"]},
        {"id": "fd", "name": "Photos", "mimeType": FOLDER},
        {"id": "in1", "name": "beach.jpg", "mimeType": "image/jpeg", "size": "30",
         "parents": ["fd"], "md5Checksum": "same"},
        {"id": "in2", "name": "beach (1).jpg", "mimeType": "image/jpeg", "size": "30",
         "parents": ["fd"], "md5Checksum": "same"},
    ]


class TestInventory(unittest.TestCase):
    def test_paths(self):
        paths = build_paths(make_files())
        self.assertEqual(paths["in1"], "Photos/beach.jpg")
        self.assertEqual(paths["root1"], "loose.jpg")

    def test_analyze_counts(self):
        a = analyze(make_files(), CATEGORIES)
        self.assertEqual(a["total_files"], 4)
        self.assertEqual(a["total_folders"], 1)
        self.assertEqual(a["root_loose_count"], 2)
        self.assertEqual(a["by_category"]["01_Photos_Images"], 3)
        self.assertEqual(len(a["exact_duplicates"]), 1)

    def test_owned_split_excludes_other_owners(self):
        files = make_files()
        for f in files:
            f["owners"] = [{"emailAddress": "me@example.com"}]
        files.append({"id": "shared1", "name": "classvid.mp4", "mimeType": "video/mp4",
                      "size": "9999", "owners": [{"emailAddress": "classmate@example.com"}]})
        a = analyze(files, CATEGORIES, current_user_email="me@example.com")
        self.assertEqual(a["owned_files"], 4)
        self.assertEqual(a["other_owned_files"], 1)
        self.assertEqual(a["total_files"], 5)
        shared_row = [r for r in a["enriched_files"] if r["id"] == "shared1"][0]
        self.assertFalse(shared_row["is_owned"])

    def test_real_root_id_counts_as_loose(self):
        # files.get/list may return the actual root folder id as parent;
        # that id is never in the fetched file list.
        files = make_files()
        files.append({"id": "rootreal", "name": "real.pdf", "mimeType": "application/pdf",
                      "size": "10", "parents": ["0AMrootid-not-in-list"]})
        a = analyze(files, CATEGORIES)
        row = [r for r in a["enriched_files"] if r["id"] == "rootreal"][0]
        self.assertTrue(row["is_root_loose"])
        self.assertEqual(a["root_loose_owned_count"], 3)

    def test_markdown_renders(self):
        from src.inventory import render_markdown

        md = render_markdown(analyze(make_files(), CATEGORIES), "2026-12-18")
        self.assertIn("READ-ONLY", md)
        self.assertIn("Loose owned files in root", md)


if __name__ == "__main__":
    unittest.main()
