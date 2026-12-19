import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.classify import load_rules
from src.duplicate_projects import build_duplicate_project_plan
from src.inventory import analyze

ROOT = os.path.join(os.path.dirname(__file__), "..")
CATS = load_rules(os.path.join(ROOT, "rules.yaml"))
FOLDER = "application/vnd.google-apps.folder"
ME = {"owners": [{"emailAddress": "me@example.com"}]}
OTHER = {"owners": [{"emailAddress": "someoneelse@example.com"}]}


def folder(fid, name, parents=None, owner=None):
    d = {"id": fid, "name": name, "mimeType": FOLDER, "parents": parents or []}
    d.update(owner or ME)
    return d


def file(fid, name, parent, size=100, md5=None, owner=None):
    d = {"id": fid, "name": name, "mimeType": "text/x-python", "parents": [parent], "size": str(size)}
    if md5:
        d["md5Checksum"] = md5
    d.update(owner or ME)
    return d


def project(prefix, fid, name, contents, owner=None):
    """contents: list of (relname, size, md5)"""
    out = [folder(fid, name, owner=owner)]
    for i, (rel, size, md5) in enumerate(contents):
        # only one level deep in this fake (rel may contain / - handled by flat names here)
        out.append(file(f"{prefix}{i}", rel, fid, size=size, md5=md5, owner=owner))
    return out


class TestDuplicateProjects(unittest.TestCase):
    def setUp(self):
        contents = [(f"file{i}.py", 100 + i, f"md5{i}") for i in range(6)]
        variant = [(f"file{i}.py", 100 + i, f"md5{i}") for i in range(3)] + [
            (f"file{i}.py", 999, f"other{i}") for i in range(3, 6)
        ]
        files = []
        files += project("a", "fa", "ProjA", contents)
        files += project("b", "fb", "ProjA copy", contents)  # exact copy, similar name
        files += project("c", "fc", "ProjB", variant)        # variant: same paths, half different
        files += project("d", "fd", "Unrelated", [(f"x{i}.txt", 5, f"z{i}") for i in range(6)])
        files += project("s", "fs", "ProjA sharedcopy", contents, owner=OTHER)  # not owned

        analysis = analyze(files, CATS, current_user_email="me@example.com")
        self.rows, self.groups, self.edges = build_duplicate_project_plan(
            analysis["enriched_files"], analysis["merge_pairs"], analysis["folder_stats"]
        )
        self.by_path = {r["folder_path"]: r for r in self.rows}

    def test_exact_copy_proposed(self):
        actions = {p: r["action"] for p, r in self.by_path.items()}
        self.assertIn("trash_proposed", actions.values())
        proposed = [p for p, a in actions.items() if a == "trash_proposed"]
        self.assertEqual(len(proposed), 1)
        self.assertTrue(proposed[0].startswith("ProjA"))

    def test_keeper_kept(self):
        keepers = [p for p, r in self.by_path.items() if r["action"] == "keep"]
        self.assertTrue(keepers)

    def test_shared_owned_excluded(self):
        self.assertNotIn("ProjA sharedcopy", self.by_path)

    def test_unrelated_not_grouped(self):
        self.assertNotIn("Unrelated", self.by_path)


if __name__ == "__main__":
    unittest.main()
