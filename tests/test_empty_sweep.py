import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.empty_sweep import build_empty_sweep_plan

FOLDER = "application/vnd.google-apps.folder"


def folder(fid, name, path=None, owned=True):
    return {"id": fid, "name": name, "mimeType": FOLDER, "category": "Folder",
            "path": path or name, "is_owned": owned}


class TestEmptySweep(unittest.TestCase):
    def test_candidates_and_order(self):
        enriched = [
            folder("1", "Proj"),
            folder("2", "EmptyParent", path="Proj/EmptyParent"),
            folder("3", "EmptyChild", path="Proj/EmptyParent/EmptyChild"),
            folder("4", "Full", path="Proj/Full"),
            folder("5", "objects", path="Proj/.git/objects"),
            folder("6", "School"),
            folder("7", "SharedEmpty", path="Proj/SharedEmpty", owned=False),
        ]
        stats = [
            {"folder_id": "1", "file_count": 2},
            {"folder_id": "2", "file_count": 0},
            {"folder_id": "3", "file_count": 0},
            {"folder_id": "4", "file_count": 2},
            {"folder_id": "5", "file_count": 0},
            {"folder_id": "6", "file_count": 0},
            {"folder_id": "7", "file_count": 0},
        ]
        rows = build_empty_sweep_plan(enriched, stats)
        paths = [r["folder_path"] for r in rows]
        # deepest first; protected top-level School excluded; shared excluded; nonempty excluded
        self.assertEqual(paths, ["Proj/.git/objects", "Proj/EmptyParent/EmptyChild", "Proj/EmptyParent"])
        by_path = {r["folder_path"]: r for r in rows}
        self.assertEqual(by_path["Proj/.git/objects"]["action"], "review")
        self.assertEqual(by_path["Proj/EmptyParent"]["action"], "trash_proposed")


if __name__ == "__main__":
    unittest.main()
