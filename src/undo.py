"""Undo a Phase 3 apply run from its log.

- Trashed items (final status "trashed"): set trashed=False (works for
  ~30 days while in Trash).
- Moved items (final status "moved"): move back to their from_parents
  (root for loose-file organizing).
Dry-run by default; --execute --confirm required to change anything.
"""
import argparse
import json
import os

from .apply import _execute_with_retry, _safe
from .auth import FULL_SCOPE, MissingCredentialsError, get_service


def load_trashed_ids(log_path):
    """Last status per folder wins; returns (folder_id, path) for trashed ones."""
    final = {}
    with open(log_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            entry = json.loads(line)
            if "folder_id" in entry and "status" in entry:
                final[entry["folder_id"]] = entry
    return [
        (fid, e.get("subtree_path", ""))
        for fid, e in final.items()
        if e.get("status") == "trashed"
    ]


def load_moved_entries(log_path):
    """Final-status 'moved' entries: dicts with file_id/from_parents/to_parent_id."""
    final = {}
    with open(log_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            entry = json.loads(line)
            if entry.get("action") == "move" and "file_id" in entry and "status" in entry:
                final[entry["file_id"]] = entry
    return [e for e in final.values() if e.get("status") == "moved"]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Restore folders trashed by an apply run")
    parser.add_argument("--log", required=True, help="logs/apply_<timestamp>.jsonl")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)

    if args.execute and not args.confirm:
        print("Refusing to execute: pass BOTH --execute and --confirm.")
        return 2

    targets = load_trashed_ids(args.log)
    moves = load_moved_entries(args.log)
    print(f"{len(targets)} items to un-trash, {len(moves)} files to move back, from {args.log}")
    if not args.execute:
        print("Dry-run only. Add --execute --confirm to restore.")
        return 0

    try:
        service = get_service(scopes=[FULL_SCOPE])
    except MissingCredentialsError as exc:
        print(str(exc))
        return 2

    restored = failed = 0
    for folder_id, path in targets:
        try:
            _execute_with_retry(
                lambda fid=folder_id: service.files().update(fileId=fid, body={"trashed": False})
            )
            restored += 1
            print(f"  restored: {_safe(path)}")
        except Exception as exc:
            failed += 1
            print(f"  FAILED: {_safe(path)}: {_safe(exc)}")
    for entry in moves:
        file_id = entry["file_id"]
        back_to = entry.get("from_parents") or ["root"]
        remove = entry.get("to_parent_id") or ""
        label = entry.get("file_name") or file_id
        try:
            _execute_with_retry(
                lambda fid=file_id, bt=",".join(back_to), rm=remove: service.files().update(
                    fileId=fid, addParents=bt, removeParents=rm, supportsAllDrives=False
                )
            )
            restored += 1
            print(f"  moved back: {_safe(label)} -> {_safe(back_to)}")
        except Exception as exc:
            failed += 1
            print(f"  FAILED move-back: {_safe(label)}: {_safe(exc)}")
    print(f"\nRestored: {restored}  Failed: {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
