import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.root_tidy import build_root_tidy_plan

FOLDER = "application/vnd.google-apps.folder"


def folder(fid, name, path=None, owned=True):
    return {"id": fid, "name": name, "mimeType": FOLDER, "category": "Folder",
            "path": path or name, "is_owned": owned}


class TestRootTidy(unittest.TestCase):
    def test_plan(self):
        enriched = [
            folder("1", "02_Videos"),
            folder("2", "Google_Docs"),
            folder("3", "School"),
            folder("4", "Unsorted_Review"),
            folder("5", "Others", path="Unsorted_Review/Others"),
            folder("6", "Top", path="Unsorted_Review/Top"),
            folder("7", "Mystery", path="Unsorted_Review/Mystery"),
        ]
        stats = [{"folder_id": str(i), "file_count": 5, "size_bytes": 50} for i in range(1, 8)]
        rows = build_root_tidy_plan(enriched, stats)
        moves = {r["folder_path"]: r for r in rows if r["action"] == "move_proposed"}
        self.assertEqual(moves["02_Videos"]["target_folder"], "Files_by_Type")
        self.assertEqual(moves["Google_Docs"]["target_folder"], "Files_by_Type")
        self.assertEqual(moves["Unsorted_Review/Others"]["target_folder"], "Personal")
        self.assertEqual(moves["Unsorted_Review/Others"]["expected_parent_id"], "4")
        self.assertEqual(moves["Unsorted_Review/Top"]["target_folder"], "School")
        self.assertNotIn("School", moves)
        self.assertNotIn("Unsorted_Review/Mystery", moves)
        # Unsorted_Review trash row must be last
        self.assertEqual(rows[-1]["folder_path"], "Unsorted_Review")
        self.assertEqual(rows[-1]["action"], "trash_proposed")


if __name__ == "__main__":
    unittest.main()
