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
from .auth import FULL_SCOPE, MissingCredentialsError, get_service, get_service_for_account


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


def load_transfer_entries(log_path):
    """Final-status 'completed' cross-account transfer entries (kind=transfer)."""
    final = {}
    with open(log_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            entry = json.loads(line)
            if entry.get("kind") == "transfer" and "status" in entry:
                key = (entry.get("src_account"), entry.get("file_id"),
                       entry.get("target_account"), entry.get("action"))
                final[key] = entry
    return [e for e in final.values() if e.get("status") == "completed"]


def load_ringo_upload_entries(log_path):
    """Completed Ringo bridge uploads created by that run (kind=ringo_upload).

    Skipped/pre-existing files (created_by_run=False) are excluded so
    undo never trashes uploads from earlier runs.
    """
    final = {}
    with open(log_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            entry = json.loads(line)
            if entry.get("kind") == "ringo_upload" and "status" in entry:
                final[(entry.get("local_path"), entry.get("target_account"))] = entry
    return [e for e in final.values()
            if e.get("status") == "completed" and e.get("created_by_run") and e.get("dst_file_id")]


def load_shortcut_entries(log_path):
    """Completed shortcut mirrors created by that run (kind=shortcut_mirror)."""
    final = {}
    with open(log_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            entry = json.loads(line)
            if entry.get("kind") == "shortcut_mirror" and "status" in entry:
                final[(entry.get("folder_id"), entry.get("target_account")
                       or entry.get("src_account"))] = entry
    return [e for e in final.values()
            if e.get("status") == "completed" and e.get("created_by_run") and e.get("dst_file_id")]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Restore folders trashed by an apply run")
    parser.add_argument("--log", required=True, help="logs/apply_<timestamp>.jsonl")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--account", help="Account from accounts.yaml (credentials/token)")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--accounts", help="Account registry path (default: config accounts_path)")
    args = parser.parse_args(argv)

    if args.execute and not args.confirm:
        print("Refusing to execute: pass BOTH --execute and --confirm.")
        return 2

    cfg = {"credentials_path": "credentials.json", "token_path": "token.json"}
    if os.path.exists(args.config):
        import yaml

        with open(args.config, encoding="utf-8") as f:
            cfg.update(yaml.safe_load(f) or {})
    if args.account:
        from .accounts import UnknownAccountError, get_account, load_registry

        try:
            entry = get_account(
                args.account,
                load_registry(
                    accounts_path=args.accounts or cfg.get("accounts_path") or "accounts.yaml",
                    config_path=args.config,
                ),
            )
        except UnknownAccountError as exc:
            print(str(exc))
            return 2
        cfg["credentials_path"] = entry["credentials_path"]
        cfg["token_path"] = entry["token_path"]

    targets = load_trashed_ids(args.log)
    moves = load_moved_entries(args.log)
    transfers = load_transfer_entries(args.log)
    ringo_uploads = load_ringo_upload_entries(args.log)
    shortcuts = load_shortcut_entries(args.log)
    print(f"{len(targets)} items to un-trash, {len(moves)} files to move back, "
          f"{len(transfers)} transfers to undo, {len(ringo_uploads)} Ringo uploads "
          f"to undo, {len(shortcuts)} shortcuts to undo, from {args.log}")
    if not args.execute:
        print("Dry-run only. Add --execute --confirm to restore.")
        return 0

    service = None

    def base_service():
        nonlocal service
        if service is None:
            service = get_service(
                scopes=[FULL_SCOPE],
                credentials_path=cfg["credentials_path"],
                token_path=cfg["token_path"],
            )
        return service

    if targets or moves:
        try:
            base_service()
        except MissingCredentialsError as exc:
            print(str(exc))
            return 2

    restored = failed = 0
    for folder_id, path in targets:
        try:
            _execute_with_retry(
                lambda fid=folder_id: base_service().files().update(fileId=fid, body={"trashed": False})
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
                lambda fid=file_id, bt=",".join(back_to), rm=remove: base_service().files().update(
                    fileId=fid, addParents=bt, removeParents=rm, supportsAllDrives=False
                )
            )
            restored += 1
            print(f"  moved back: {_safe(label)} -> {_safe(back_to)}")
        except Exception as exc:
            failed += 1
            print(f"  FAILED move-back: {_safe(label)}: {_safe(exc)}")
    svc_cache = {}
    accounts_path = args.accounts or cfg.get("accounts_path") or "accounts.yaml"

    def svc_for(account):
        if account not in svc_cache:
            svc_cache[account] = get_service_for_account(
                account, scopes=[FULL_SCOPE],
                accounts_path=accounts_path, config_path=args.config)
        return svc_cache[account]

    if transfers:
        for e in transfers:
            action = e.get("action")
            src_id, dst_id = e.get("file_id"), e.get("dst_file_id")
            label = e.get("file_name") or src_id
            try:
                if action in ("copy", "shortcut"):
                    _execute_with_retry(lambda fid=dst_id, a=e.get("target_account"):
                                        svc_for(a).files().update(fileId=fid, body={"trashed": True}))
                elif action == "move":
                    if (e.get("src_account") or "").lower() == (e.get("target_account") or "").lower() \
                            and dst_id == src_id:
                        back_to = ",".join(e.get("from_parents") or ["root"])
                        _execute_with_retry(lambda fid=src_id, bt=back_to, rm=e.get("target_parent_id") or "",
                                            a=e.get("src_account"):
                                            svc_for(a).files().update(
                                                fileId=fid, addParents=bt, removeParents=rm,
                                                supportsAllDrives=False))
                    else:
                        # Trash the uploaded copy, then un-trash the source (~30d window).
                        _execute_with_retry(lambda fid=dst_id, a=e.get("target_account"):
                                            svc_for(a).files().update(fileId=fid, body={"trashed": True}))
                        _execute_with_retry(lambda fid=src_id, a=e.get("src_account"):
                                            svc_for(a).files().update(fileId=fid, body={"trashed": False}))
                else:
                    continue
                restored += 1
                print(f"  transfer undone: {_safe(label)} ({action})")
            except Exception as exc:
                failed += 1
                print(f"  FAILED transfer-undo: {_safe(label)}: {_safe(exc)}")
    for e in ringo_uploads:
        label = e.get("uploaded_name") or e.get("file_name") or e.get("local_path")
        try:
            _execute_with_retry(lambda fid=e.get("dst_file_id"), a=e.get("target_account"):
                                svc_for(a).files().update(fileId=fid, body={"trashed": True}))
            restored += 1
            print(f"  ringo upload undone: {_safe(label)}")
        except Exception as exc:
            failed += 1
            print(f"  FAILED ringo-undo: {_safe(label)}: {_safe(exc)}")
    for e in shortcuts:
        label = e.get("uploaded_name") or e.get("file_name") or e.get("folder_id")
        try:
            _execute_with_retry(lambda fid=e.get("dst_file_id"), a=e.get("src_account"):
                                svc_for(a).files().update(fileId=fid, body={"trashed": True}))
            restored += 1
            print(f"  shortcut undone: {_safe(label)}")
        except Exception as exc:
            failed += 1
            print(f"  FAILED shortcut-undo: {_safe(label)}: {_safe(exc)}")
    print(f"\nRestored: {restored}  Failed: {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
