import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.review_cleanup import build_review_cleanup_plan

FOLDER = "application/vnd.google-apps.folder"


def folder(fid, name, path=None, owned=True):
    return {"id": fid, "name": name, "mimeType": FOLDER, "category": "Folder",
            "path": path or name, "is_owned": owned}


class TestReviewCleanup(unittest.TestCase):
    def test_empty_trashed_nonempty_grouped(self):
        enriched = [
            folder("1", "Anime Opening"),
            folder("2", "Others"),
            folder("3", "MMW Print"),                    # empty namesake at root
            folder("4", "MMW Print", path="School/MMW Print"),  # nested, ignored
            folder("5", "School"),
        ]
        stats = [
            {"folder_id": "1", "file_count": 0, "size_bytes": 0},
            {"folder_id": "2", "file_count": 13, "size_bytes": 100},
            {"folder_id": "3", "file_count": 0, "size_bytes": 0},
            {"folder_id": "4", "file_count": 2, "size_bytes": 50},
            {"folder_id": "5", "file_count": 20, "size_bytes": 200},
        ]
        rows = build_review_cleanup_plan(enriched, stats)
        by_path = {r["folder_path"]: r for r in rows}
        self.assertEqual(set(by_path), {"Anime Opening", "Others", "MMW Print"})
        self.assertEqual(by_path["Anime Opening"]["action"], "trash_proposed")
        self.assertEqual(by_path["MMW Print"]["action"], "trash_proposed")
        self.assertEqual(by_path["Others"]["action"], "move_proposed")
        self.assertEqual(by_path["Others"]["target_folder"], "Unsorted_Review")

    def test_nonempty_namesake_not_trashed(self):
        enriched = [folder("1", "jeolee")]
        stats = [{"folder_id": "1", "file_count": 3, "size_bytes": 10}]
        rows = build_review_cleanup_plan(enriched, stats)
        self.assertEqual(rows[0]["action"], "review")


if __name__ == "__main__":
    unittest.main()
