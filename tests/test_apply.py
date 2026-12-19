import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.apply import apply_rows, verify_row, verify_rows
from src.undo import load_moved_entries, load_trashed_ids

FOLDER = "application/vnd.google-apps.folder"


class _Req:
    def __init__(self, value):
        self.value = value

    def execute(self):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


class FakeFiles:
    def __init__(self, live_by_id, existing_folders=None):
        self.live_by_id = live_by_id
        self.updated = []
        self.created = []
        self.existing_folders = existing_folders or []

    def get(self, fileId, fields=None):
        return _Req(self.live_by_id[fileId])

    def update(self, fileId=None, body=None, **kw):
        self.updated.append({"fileId": fileId, "body": body, **kw})
        return _Req({})

    def list(self, **kw):
        return _Req({"files": self.existing_folders})

    def create(self, body=None, fields=None):
        self.created.append(body)
        return _Req({"id": f"created-{body['name']}", "name": body["name"]})


class FakeService:
    def __init__(self, live_by_id, existing_folders=None):
        self._files = FakeFiles(live_by_id, existing_folders)

    def files(self):
        return self._files


def row(fid, path):
    return {"action": "trash", "folder_id": fid, "subtree_path": path, "file_count": "10", "size_bytes": "100"}


def live(name, **kw):
    d = {"id": "x", "name": name, "mimeType": FOLDER, "trashed": False,
         "capabilities": {"canTrash": True}}
    d.update(kw)
    return d


class TestApply(unittest.TestCase):
    def test_verify_ok_and_mismatches(self):
        svc = FakeService({
            "1": live("venv"),
            "2": live("renamed"),
            "3": live("venv", capabilities={"canTrash": False}),
            "4": live("venv", trashed=True),
        })
        self.assertEqual(verify_row(svc, row("1", "Proj/venv"))[0], "ok")
        self.assertEqual(verify_row(svc, row("2", "Proj/venv"))[0], "name_mismatch")
        self.assertEqual(verify_row(svc, row("3", "Proj/venv"))[0], "not_trashable")
        self.assertEqual(verify_row(svc, row("4", "Proj/venv"))[0], "already_trashed")

    def test_execute_only_verified_and_logs(self):
        svc = FakeService({"1": live("venv"), "2": live("other")})
        rows = [row("1", "Proj/venv"), row("2", "Proj/__pycache__")]
        results = verify_rows(svc, rows)
        with tempfile.TemporaryDirectory() as td:
            log_path = os.path.join(td, "apply.jsonl")
            with patch("src.apply.time.sleep", lambda *_: None):
                summary = apply_rows(svc, results, log_path, execute=True)
            self.assertEqual(summary["executed"], 1)
            self.assertEqual(svc.files().updated, [{"fileId": "1", "body": {"trashed": True}}])
            targets = load_trashed_ids(log_path)
            self.assertEqual(targets, [("1", "Proj/venv")])

    def test_move_file_creates_folder_and_logs(self):
        live_file = {"id": "f1", "name": "pic.jpg", "mimeType": "image/jpeg",
                     "trashed": False, "parents": ["root"],
                     "capabilities": {"canEdit": True, "canTrash": True}}
        svc = FakeService({"f1": live_file})
        move_row = {"action": "move_proposed", "target_type": "file", "file_id": "f1",
                    "file_name": "pic.jpg", "current_path": "pic.jpg",
                    "target_folder": "01_Photos_Images", "file_count": "1", "size_bytes": "10"}
        self.assertEqual(verify_row(svc, move_row)[0], "ok")
        results = verify_rows(svc, [move_row])
        with tempfile.TemporaryDirectory() as td:
            log_path = os.path.join(td, "apply.jsonl")
            summary = apply_rows(svc, results, log_path, execute=True)
            self.assertEqual(summary["executed"], 1)
            self.assertEqual(svc.files().created[0]["name"], "01_Photos_Images")
            upd = svc.files().updated[0]
            self.assertEqual(upd["addParents"], "created-01_Photos_Images")
            self.assertEqual(upd["removeParents"], "root")
            moves = load_moved_entries(log_path)
            self.assertEqual(len(moves), 1)
            self.assertEqual(moves[0]["to_parent_id"], "created-01_Photos_Images")

    def test_move_folder_to_topic(self):
        live_folder = {"id": "tf1", "name": "Ringo_Mania", "mimeType": FOLDER,
                       "trashed": False, "parents": ["root"],
                       "capabilities": {"canEdit": True}}
        svc = FakeService({"tf1": live_folder},
                          existing_folders=[{"id": "topic1", "name": "Ringo_Projects", "parents": ["root"]}])
        move_row = {"action": "move_proposed", "target_type": "folder", "folder_id": "tf1",
                    "file_name": "Ringo_Mania", "folder_path": "Ringo_Mania",
                    "target_folder": "Ringo_Projects", "file_count": "382", "size_bytes": "100"}
        self.assertEqual(verify_row(svc, move_row)[0], "ok")
        results = verify_rows(svc, [move_row])
        with tempfile.TemporaryDirectory() as td:
            log_path = os.path.join(td, "apply.jsonl")
            summary = apply_rows(svc, results, log_path, execute=True)
            self.assertEqual(summary["executed"], 1)
            self.assertEqual(svc.files().created, [])  # topic folder already existed
            upd = svc.files().updated[0]
            self.assertEqual(upd["addParents"], "topic1")
            self.assertEqual(upd["removeParents"], "root")
            moves = load_moved_entries(log_path)
            self.assertEqual(moves[0]["file_id"], "tf1")
            self.assertEqual(moves[0]["to_folder_name"], "Ringo_Projects")

    def test_move_folder_with_real_root_id(self):
        # files.get returns the actual root folder id, not literal 'root'
        live_folder = {"id": "tf9", "name": "Skins", "mimeType": FOLDER,
                       "trashed": False, "parents": ["ROOTID"],
                       "capabilities": {"canEdit": True}}
        svc = FakeService({"tf9": live_folder, "root": {"id": "ROOTID"}})
        move_row = {"action": "move_proposed", "target_type": "folder", "folder_id": "tf9",
                    "file_name": "Skins", "folder_path": "Skins",
                    "target_folder": "Media_Assets", "file_count": "931"}
        self.assertEqual(verify_row(svc, move_row)[0], "ok")

    def test_move_from_expected_parent(self):
        live_folder = {"id": "uf1", "name": "Others", "mimeType": FOLDER,
                       "trashed": False, "parents": ["unsorted-id"],
                       "capabilities": {"canEdit": True}}
        svc = FakeService({"uf1": live_folder})
        move_row = {"action": "move_proposed", "target_type": "folder", "folder_id": "uf1",
                    "file_name": "Others", "folder_path": "Unsorted_Review/Others",
                    "target_folder": "Personal", "expected_parent_id": "unsorted-id",
                    "file_count": "13"}
        self.assertEqual(verify_row(svc, move_row)[0], "ok")
        bad = dict(move_row, expected_parent_id="other-id")
        self.assertEqual(verify_row(svc, bad)[0], "not_at_expected_parent")

    def test_move_not_at_root_rejected(self):
        live_file = {"id": "f1", "name": "pic.jpg", "mimeType": "image/jpeg",
                     "trashed": False, "parents": ["somefolder"],
                     "capabilities": {"canEdit": True}}
        svc = FakeService({"f1": live_file})
        move_row = {"action": "move_proposed", "file_id": "f1", "file_name": "pic.jpg",
                    "target_folder": "01_Photos_Images", "file_count": "1"}
        self.assertEqual(verify_row(svc, move_row)[0], "not_at_root")

    def test_file_trash_row(self):
        live_file = {"id": "f2", "name": "dup.pdf", "mimeType": "application/pdf",
                     "trashed": False, "parents": ["Proj"],
                     "capabilities": {"canTrash": True}}
        svc = FakeService({"f2": live_file})
        trash_row = {"action": "trash_proposed", "target_type": "file", "file_id": "f2",
                     "file_name": "dup.pdf", "current_path": "Proj/dup.pdf",
                     "file_count": "1", "size_bytes": "50"}
        self.assertEqual(verify_row(svc, trash_row)[0], "ok")
        results = verify_rows(svc, [trash_row])
        with tempfile.TemporaryDirectory() as td:
            log_path = os.path.join(td, "apply.jsonl")
            summary = apply_rows(svc, results, log_path, execute=True)
            self.assertEqual(summary["executed"], 1)
            self.assertEqual(svc.files().updated[0]["body"], {"trashed": True})

    def test_dry_run_executes_nothing(self):
        svc = FakeService({"1": live("venv")})
        results = verify_rows(svc, [row("1", "Proj/venv")])
        summary = apply_rows(svc, results, "unused.jsonl", execute=False)
        self.assertEqual(summary["executed"], 0)
        self.assertEqual(svc.files().updated, [])


if __name__ == "__main__":
    unittest.main()
