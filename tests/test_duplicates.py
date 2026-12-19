import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.duplicates import (
    find_exact_duplicates,
    find_probable_duplicates,
    proposed_suffix_name,
)


def f(fid, name, size, md5=None, created="2024-01-01T00:00:00Z", mime="application/pdf"):
    d = {"id": fid, "name": name, "size": str(size), "createdTime": created, "mimeType": mime}
    if md5:
        d["md5Checksum"] = md5
    return d


class TestDuplicates(unittest.TestCase):
    def test_exact_group_keeper_is_oldest(self):
        files = [
            f("2", "report.pdf", 100, md5="abc", created="2025-01-01T00:00:00Z"),
            f("1", "report.pdf", 100, md5="abc", created="2024-01-01T00:00:00Z"),
            f("3", "other.pdf", 50, md5="zzz"),
        ]
        groups = find_exact_duplicates(files)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["keeper_id"], "1")
        names = {m["id"]: m["proposed_name"] for m in groups[0]["files"]}
        self.assertEqual(names["1"], "report.pdf")
        self.assertEqual(names["2"], "report (1).pdf")
        self.assertEqual(groups[0]["wasted_bytes"], 100)

    def test_proposed_suffix_strips_existing_copy(self):
        self.assertEqual(proposed_suffix_name("report - copy.pdf", 1), "report (1).pdf")
        self.assertEqual(proposed_suffix_name("report (2).pdf", 1), "report (1).pdf")

    def test_probable_google_native(self):
        files = [
            f("1", "Notes", 0, mime="application/vnd.google-apps.document"),
            f("2", "Notes (1)", 0, mime="application/vnd.google-apps.document"),
        ]
        # size 0 google-native files are intentionally not grouped (no signal)
        self.assertEqual(find_probable_duplicates(files), [])

        files2 = [
            f("1", "Budget", 200, mime="application/vnd.google-apps.spreadsheet"),
            f("2", "Budget - copy", 200, mime="application/vnd.google-apps.spreadsheet"),
        ]
        groups = find_probable_duplicates(files2)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["kind"], "probable")


if __name__ == "__main__":
    unittest.main()
