import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.folders import (
    compute_folder_stats,
    find_merge_candidates,
    group_candidates,
    normalize_folder_name,
)

FOLDER = "application/vnd.google-apps.folder"


def folder(fid, name, parents=None):
    return {"id": fid, "name": name, "mimeType": FOLDER, "parents": parents or []}


def file(fid, name, parent, mime, size=100):
    return {"id": fid, "name": name, "mimeType": mime, "parents": [parent], "size": str(size)}


class TestFolders(unittest.TestCase):
    def setUp(self):
        self.files = [
            folder("f1", "Photos"), folder("f2", "photo"),
            folder("f3", "Work"), folder("f4", "Work Files"),
            folder("f5", "Empty Stuff"), folder("f6", "Recipes"), folder("f7", "Finance"),
            file("a1", "beach.jpg", "f1", "image/jpeg"),
            file("a2", "mountain.jpg", "f2", "image/jpeg"),
            file("b1", "plan.pdf", "f3", "application/pdf"),
            file("b2", "meeting.pdf", "f4", "application/pdf"),
            file("c1", "pasta.txt", "f6", "text/plain"),
            file("d1", "budget.xlsx", "f7",
                 "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ]
        cats = {"a1": "01_Photos_Images", "a2": "01_Photos_Images",
                "b1": "04_Documents_PDFs", "b2": "04_Documents_PDFs",
                "c1": "04_Documents_PDFs", "d1": "05_Spreadsheets"}
        paths = {f["id"]: f["name"] for f in self.files}
        self.stats = compute_folder_stats(self.files, cats, paths)
        self.pairs = find_merge_candidates(self.stats)

    def test_normalization(self):
        self.assertEqual(normalize_folder_name("Photos"), "photo")
        self.assertEqual(normalize_folder_name("Work Files"), "work")
        self.assertEqual(normalize_folder_name("Work"), normalize_folder_name("Work Files"))

    def test_empty_folder_detected(self):
        empty = [s["name"] for s in self.stats if s["empty"]]
        self.assertEqual(empty, ["Empty Stuff"])

    def test_merge_candidates_found(self):
        pair_names = {tuple(sorted((p["folder_a"], p["folder_b"]))) for p in self.pairs}
        self.assertIn(tuple(sorted(("Photos", "photo"))), pair_names)
        self.assertIn(tuple(sorted(("Work", "Work Files"))), pair_names)

    def test_unrelated_not_paired(self):
        for p in self.pairs:
            self.assertNotEqual({p["folder_a"], p["folder_b"]}, {"Recipes", "Finance"})

    def test_groups(self):
        groups = group_candidates(self.pairs)
        group_paths = [sorted(g["name"] for g in grp) for grp in groups]
        self.assertIn(["Photos", "photo"], group_paths)
        self.assertIn(["Work", "Work Files"], group_paths)

    def test_deep_venv_folders_excluded_from_merges(self):
        from src.folders import _is_merge_worthy

        self.assertFalse(_is_merge_worthy("Work/venv"))
        self.assertFalse(_is_merge_worthy("A/B/C"))
        self.assertTrue(_is_merge_worthy("Photos"))
        self.assertTrue(_is_merge_worthy("Work/Projects"))

    def test_reasons_present(self):
        photos_pair = [p for p in self.pairs if {p["folder_a"], p["folder_b"]} == {"Photos", "photo"}][0]
        self.assertTrue(any("identical" in r for r in photos_pair["reasons"]))


if __name__ == "__main__":
    unittest.main()
