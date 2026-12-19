import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.topics import build_topic_plan, load_topic_rules, match_topic

ROOT = os.path.join(os.path.dirname(__file__), "..")
OVERRIDES, TOPICS = load_topic_rules(os.path.join(ROOT, "topics.yaml"))
FOLDER = "application/vnd.google-apps.folder"


def folder(fid, name, path=None, owned=True):
    return {"id": fid, "name": name, "mimeType": FOLDER, "category": "Folder",
            "path": path or name, "is_owned": owned}


class TestTopics(unittest.TestCase):
    def test_real_rules(self):
        self.assertEqual(match_topic("Ringo_Mania", OVERRIDES, TOPICS)[0], "Ringo_Projects")
        self.assertEqual(match_topic("Introduction", OVERRIDES, TOPICS)[0], "Ringo_Projects")
        self.assertEqual(match_topic("Important Codes", OVERRIDES, TOPICS)[0], "Coding_Projects")
        self.assertEqual(match_topic("Anime Profiles", OVERRIDES, TOPICS)[0], "Media_Assets")
        self.assertEqual(match_topic("Fil", OVERRIDES, TOPICS)[0], "School")
        self.assertEqual(match_topic("FinderBot", OVERRIDES, TOPICS)[0], "Coding_Projects")
        self.assertEqual(match_topic("ZzzUnknown", OVERRIDES, TOPICS)[0], "Unsorted_Review")

    def test_plan_filters(self):
        enriched = [
            folder("1", "Ringo_Mania"),
            folder("2", "Videos"),
            folder("3", "Nested", path="Videos/Nested"),
            folder("4", "SharedFolder", owned=False),
            folder("5", "EmptyThing"),
        ]
        stats = [
            {"folder_id": "1", "file_count": 10, "size_bytes": 100},
            {"folder_id": "2", "file_count": 5, "size_bytes": 50},
            {"folder_id": "3", "file_count": 3, "size_bytes": 30},
            {"folder_id": "4", "file_count": 9, "size_bytes": 90},
            {"folder_id": "5", "file_count": 0, "size_bytes": 0},
        ]
        rows = build_topic_plan(enriched, stats, OVERRIDES, TOPICS)
        paths = {r["folder_path"] for r in rows}
        self.assertEqual(paths, {"Ringo_Mania", "Videos", "EmptyThing"})  # nested+shared excluded
        by_path = {r["folder_path"]: r for r in rows}
        self.assertEqual(by_path["Ringo_Mania"]["action"], "move_proposed")
        self.assertEqual(by_path["EmptyThing"]["action"], "review")


if __name__ == "__main__":
    unittest.main()
