import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.plan import build_plan

FOLDER = "application/vnd.google-apps.folder"


def folder(fid, name, parents=None, **kw):
    d = {"id": fid, "name": name, "mimeType": FOLDER, "parents": parents or []}
    d.update(kw)
    return d


def file(fid, name, parent, size=100, **kw):
    d = {"id": fid, "name": name, "mimeType": "text/x-python", "parents": [parent], "size": str(size)}
    d.update(kw)
    return d


def make_files():
    return [
        folder("proj", "MyProj"),
        folder("venv", "venv", parents=["proj"]),
        folder("sp", "site-packages", parents=["venv"]),
        file("v1", "a.py", "sp"), file("v2", "b.py", "sp"),
        folder("src", "src", parents=["proj"]),
        file("m1", "main.py", "src"),
        folder("pc", "__pycache__", parents=["src"]),
        file("p1", "main.cpython.pyc", "pc"),
        folder("app", "RingoApp"),
        folder("internal", "_internal", parents=["app"]),
        folder("sp2", "site-packages", parents=["internal"]),
        file("s1", "bundled.pyd", "sp2"),
        folder("nm", "node_modules", parents=["proj"]),
        file("n1", "index.js", "nm"),
        folder("nested_venv", "venv", parents=["sp"]),  # venv inside venv: not a separate root
        file("nv1", "deep.py", "nested_venv"),
    ]


class TestPlan(unittest.TestCase):
    def setUp(self):
        self.rows = build_plan(make_files())
        self.by_path = {r["subtree_path"]: r for r in self.rows}

    def test_venv_root_only_topmost(self):
        self.assertIn("MyProj/venv", self.by_path)
        self.assertEqual(self.by_path["MyProj/venv"]["tier"], "A")
        self.assertEqual(self.by_path["MyProj/venv"]["action"], "trash")
        # v1, v2, nv1 counted once via the top venv root
        self.assertEqual(self.by_path["MyProj/venv"]["file_count"], 3)
        self.assertNotIn("MyProj/venv/Lib/site-packages", self.by_path)

    def test_pycache_and_node_modules(self):
        self.assertEqual(self.by_path["MyProj/src/__pycache__"]["action"], "trash")
        self.assertEqual(self.by_path["MyProj/node_modules"]["file_count"], 1)

    def test_site_packages_outside_venv_is_review(self):
        row = self.by_path["RingoApp/_internal/site-packages"]
        self.assertEqual(row["tier"], "B")
        self.assertEqual(row["action"], "review")

    def test_normal_source_not_listed(self):
        self.assertNotIn("MyProj/src", self.by_path)
        for r in self.rows:
            self.assertNotEqual(r["subtree_path"], "MyProj")

    def test_shared_flagged(self):
        files = make_files()
        for f in files:
            if f["id"] == "v1":
                f["shared"] = True
        rows = build_plan(files)
        venv_row = [r for r in rows if r["subtree_path"] == "MyProj/venv"][0]
        self.assertTrue(venv_row["contains_shared"])


if __name__ == "__main__":
    unittest.main()
