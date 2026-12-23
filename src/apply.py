"""Phase 3: apply an approved venv purge plan (move subtrees to Trash).

Safety model:
- Default mode is a LIVE verification dry-run: re-checks every planned
  folder on Drive (exists, is a folder, name matches, not trashed,
  canTrash) and reports. It changes nothing.
- Trashing happens only with BOTH --execute and --confirm.
- Every executed row is appended to logs/apply_<timestamp>.jsonl
  (the undo manifest for src/undo.py) before moving to the next row.
- Rows failing verification are skipped, never forced.

Usage:
    python -m src.apply                 # verify only (read-only scope)
    python -m src.apply --execute --confirm [--limit N]
"""
import argparse
import csv
import glob
import json
import os
import time
from datetime import datetime, timezone

from .auth import FULL_SCOPE, READONLY_SCOPE, MissingCredentialsError, get_service
from .classify import FOLDER_MIME

_GET_FIELDS = "id,name,mimeType,trashed,capabilities(canTrash,canDelete,canEdit),parents"

TRASH_ACTIONS = {"trash", "trash_proposed"}
MOVE_ACTIONS = {"move", "move_proposed"}


def _safe(s):
    """ASCII-safe rendering for console prints (cp1252 chokes on some filenames)."""
    return str(s).encode("ascii", "backslashreplace").decode("ascii")


def _execute_with_retry(request_factory, retries=5):
    for attempt in range(retries):
        try:
            return request_factory().execute()
        except Exception as exc:
            status = getattr(exc, "status_code", None) or getattr(
                getattr(exc, "resp", None), "status", None
            )
            if status not in (403, 429, 500, 503) or attempt == retries - 1:
                raise
            wait = 2**attempt * 2
            print(f"  API error {status}, retrying in {wait}s...", flush=True)
            time.sleep(wait)


def load_plan(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _row_id(row):
    return row.get("folder_id") or row.get("file_id") or row.get("id")


def _resolve_root_id(service):
    """Real My Drive root folder id (files.get returns it, not the literal 'root')."""
    cached = getattr(service, "_organizer_root_id", None)
    if cached:
        return cached
    try:
        root = _execute_with_retry(lambda: service.files().get(fileId="root", fields="id"))
        rid = root.get("id") or "root"
    except Exception:
        rid = "root"
    try:
        service._organizer_root_id = rid
    except Exception:
        pass
    return rid


def _is_at_root(parents, root_id):
    if not parents:
        return True
    return set(parents) == {"root"} or set(parents) == {root_id}


def _expected_tail_name(row):
    path = row.get("subtree_path") or row.get("folder_path") or row.get("current_path") or ""
    return path.rstrip("/").split("/")[-1]


def _expected_name(row):
    return row.get("file_name") or _expected_tail_name(row)


def verify_row(service, row):
    """Check one planned item against live Drive.

    Returns (status, reason, live_name, live_parents).
    Dispatches on row kind: move (file at root), file trash, folder trash.
    """
    item_id = _row_id(row)
    try:
        live = _execute_with_retry(
            lambda: service.files().get(fileId=item_id, fields=_GET_FIELDS)
        )
    except Exception as exc:
        return "missing", f"files.get failed: {exc}", None, []
    parents = live.get("parents") or []
    if live.get("trashed"):
        return "already_trashed", "already in Trash", live.get("name"), parents

    caps = live.get("capabilities") or {}
    if row.get("action") in MOVE_ACTIONS:
        is_folder_row = row.get("target_type") == "folder"
        if is_folder_row and live.get("mimeType") != FOLDER_MIME:
            return "not_folder", f"mimeType is {live.get('mimeType')}", live.get("name"), parents
        if not is_folder_row and live.get("mimeType") == FOLDER_MIME:
            return "not_file", "live item is a folder", live.get("name"), parents
        if (live.get("name") or "") != _expected_name(row):
            return "name_mismatch", f"live name '{live.get('name')}' != planned '{_expected_name(row)}'", live.get("name"), parents
        expected_parent = row.get("expected_parent_id")
        if expected_parent:
            if set(parents) != {expected_parent}:
                return "not_at_expected_parent", f"parents are {parents}, expected [{expected_parent}]", live.get("name"), parents
        elif not _is_at_root(parents, _resolve_root_id(service)):
            return "not_at_root", f"parents are {parents}, expected root only", live.get("name"), parents
        if caps.get("canEdit") is False:
            return "not_editable", "canEdit is False (likely owned by someone else)", live.get("name"), parents
        return "ok", "verified", live.get("name"), parents

    if row.get("target_type") == "file":
        if live.get("mimeType") == FOLDER_MIME:
            return "not_file", "live item is a folder", live.get("name"), parents
        if (live.get("name") or "") != _expected_name(row):
            return "name_mismatch", f"live name '{live.get('name')}' != planned '{_expected_name(row)}'", live.get("name"), parents
        if caps.get("canTrash") is False:
            return "not_trashable", "canTrash is False (likely owned by someone else)", live.get("name"), parents
        return "ok", "verified", live.get("name"), parents

    # folder trash (default)
    if live.get("mimeType") != FOLDER_MIME:
        return "not_folder", f"mimeType is {live.get('mimeType')}", live.get("name"), parents
    expected = _expected_tail_name(row)
    if (live.get("name") or "") != expected:
        return (
            "name_mismatch",
            f"live name '{live.get('name')}' != planned '{expected}'",
            live.get("name"),
            parents,
        )
    if caps.get("canTrash") is False:
        return "not_trashable", "canTrash is False (likely owned by someone else)", live.get("name"), parents
    return "ok", "verified", live.get("name"), parents


def verify_rows(service, rows):
    results = []
    for i, row in enumerate(rows, 1):
        status, reason, live_name, live_parents = verify_row(service, row)
        results.append({**row, "verify_status": status, "reason": reason,
                        "live_name": live_name, "live_parents": live_parents})
        if i % 50 == 0:
            print(f"  verified {i}/{len(rows)}...", flush=True)
    return results


def _trash_folder(service, folder_id):
    return _execute_with_retry(
        lambda: service.files().update(fileId=folder_id, body={"trashed": True})
    )


def find_or_create_folder(service, name, cache):
    """Find a root-level folder by exact name, or create it (execute mode only)."""
    if name in cache:
        return cache[name]
    resp = _execute_with_retry(
        lambda: service.files().list(
            q=f"name = '{name}' and mimeType = '{FOLDER_MIME}' and trashed = false",
            spaces="drive", corpora="user", supportsAllDrives=False,
            includeItemsFromAllDrives=False, fields="files(id,name,parents)",
        )
    )
    root_id = _resolve_root_id(service)
    for f in resp.get("files", []):
        if _is_at_root(f.get("parents") or [], root_id):
            cache[name] = f["id"]
            return f["id"]
    created = _execute_with_retry(
        lambda: service.files().create(
            body={"name": name, "mimeType": FOLDER_MIME}, fields="id,name"
        )
    )
    cache[name] = created["id"]
    print(f"  created folder: {_safe(name)}", flush=True)
    return created["id"]


def _move_file(service, file_id, from_parents, to_parent_id):
    remove = ",".join(from_parents) if from_parents else "root"
    return _execute_with_retry(
        lambda: service.files().update(
            fileId=file_id, addParents=to_parent_id, removeParents=remove,
            supportsAllDrives=False,
        )
    )


def apply_rows(service, results, log_path, execute=False, limit=None):
    """Execute verified rows: trash folders/files, or move files.

    Writes a JSONL undo log when executing (pending + completion records).
    """
    actionable = TRASH_ACTIONS | MOVE_ACTIONS
    targets = [r for r in results if r["action"] in actionable and r["verify_status"] == "ok"]
    if limit is not None:
        targets = targets[:limit]
    summary = {"planned_trash": sum(1 for r in results if r["action"] in TRASH_ACTIONS),
               "planned_move": sum(1 for r in results if r["action"] in MOVE_ACTIONS),
               "verified_ok": len([r for r in results if r["action"] in actionable and r["verify_status"] == "ok"]),
               "executed": 0, "failed": 0, "skipped": len(results) - len(targets)}
    if not execute:
        return summary

    os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
    folder_cache = {}
    with open(log_path, "a", encoding="utf-8") as log:
        for row in targets:
            item_id = _row_id(row)
            display = row.get("subtree_path") or row.get("folder_path") or row.get("current_path") or row.get("file_name") or item_id
            if row["action"] in MOVE_ACTIONS:
                entry = {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "action": "move",
                    "file_id": item_id,
                    "file_name": row.get("file_name") or row.get("live_name"),
                    "from_parents": row.get("live_parents") or ["root"],
                    "to_folder_name": row.get("target_folder"),
                    "status": "pending",
                }
            else:
                entry = {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "action": "trash",
                    "folder_id": item_id,
                    "subtree_path": display,
                    "file_count": row.get("file_count"),
                    "size_bytes": row.get("size_bytes"),
                    "status": "pending",
                }
            log.write(json.dumps(entry) + "\n")
            log.flush()
            try:
                if row["action"] in MOVE_ACTIONS:
                    target_id = find_or_create_folder(service, row["target_folder"], folder_cache)
                    entry["to_parent_id"] = target_id
                    _move_file(service, item_id, entry["from_parents"], target_id)
                    entry["status"] = "moved"
                    print(f"  moved: {_safe(display)} -> {_safe(row['target_folder'])}/", flush=True)
                else:
                    _trash_folder(service, item_id)
                    entry["status"] = "trashed"
                    print(f"  trashed: {_safe(display)}", flush=True)
                summary["executed"] += 1
            except Exception as exc:
                entry["status"] = f"failed: {_safe(exc)}"
                summary["failed"] += 1
                print(f"  FAILED: {_safe(display)}: {_safe(exc)}", flush=True)
            log.write(json.dumps({**entry, "event": "complete"}) + "\n")
            log.flush()
    return summary


def _latest_plan(output_dir):
    candidates = sorted(glob.glob(os.path.join(output_dir, "venv_purge_plan_*.csv")))
    return candidates[-1] if candidates else None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Apply venv purge plan (Phase 3). Dry-run by default.")
    parser.add_argument("--plan", help="Plan CSV (default: latest in reports/)")
    parser.add_argument("--output-dir", help="Plan search dir (default: reports/, or "
                    "reports/<account>/ with --account)")
    parser.add_argument("--log-dir", help="Undo-log dir (default: logs/, or logs/<account>/ "
                    "with --account)")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--account", help="Account from accounts.yaml (for credentials/token "
                    "and per-account plan/log dirs)")
    parser.add_argument("--accounts", help="Account registry path (default: config accounts_path)")
    parser.add_argument("--execute", action="store_true", help="Actually move verified folders to Trash")
    parser.add_argument("--confirm", action="store_true", help="Required together with --execute")
    parser.add_argument("--limit", type=int, help="Only act on the first N verified rows (smoke test)")
    args = parser.parse_args(argv)

    if args.execute and not args.confirm:
        print("Refusing to execute: pass BOTH --execute and --confirm.")
        return 2

    cfg = {"credentials_path": "credentials.json", "token_path": "token.json",
           "output_dir": "reports"}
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
    output_dir = args.output_dir or (
        os.path.join(cfg.get("output_dir") or "reports", args.account)
        if args.account else "reports"
    )
    log_dir = args.log_dir or (os.path.join("logs", args.account) if args.account else "logs")

    plan_path = args.plan or _latest_plan(output_dir)
    if not plan_path or not os.path.exists(plan_path):
        print("No plan CSV found. Run `python -m src.plan` first.")
        return 2
    all_rows = load_plan(plan_path)
    rows = [r for r in all_rows if r.get("action") in (TRASH_ACTIONS | MOVE_ACTIONS)]
    print(f"Plan: {plan_path}")
    n_trash = sum(1 for r in rows if r["action"] in TRASH_ACTIONS)
    n_move = sum(1 for r in rows if r["action"] in MOVE_ACTIONS)
    print(f"Rows: {len(rows)} actioned ({n_trash} trash, {n_move} move)\n")

    scopes = [FULL_SCOPE] if args.execute else [READONLY_SCOPE]
    try:
        service = get_service(scopes=scopes, credentials_path=cfg["credentials_path"],
                              token_path=cfg["token_path"])
    except MissingCredentialsError as exc:
        print(str(exc))
        return 2

    mode = "EXECUTE" if args.execute else "DRY-RUN verification"
    print(f"[{mode}] Verifying {len(rows)} folders against live Drive...")
    results = verify_rows(service, rows)

    from collections import Counter

    counts = Counter(r["verify_status"] for r in results)
    print("\nVerification results:")
    for status, n in counts.most_common():
        print(f"  {status}: {n}")
    ok_trash_files = sum(int(r.get("file_count") or 1) for r in results
                         if r["verify_status"] == "ok" and r.get("action") in TRASH_ACTIONS)
    print(f"Items in verified-ok subtrees: {ok_trash_files} files to trash, "
          f"{sum(1 for r in results if r['verify_status'] == 'ok' and r.get('action') in MOVE_ACTIONS)} files to move")

    os.makedirs(log_dir, exist_ok=True)
    verify_log = os.path.join(log_dir, f"verify_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
    with open(verify_log, "w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r) + "\n")

    if not args.execute:
        print(f"\nDry-run only - nothing changed. Verification log: {verify_log}")
        print("To execute: python -m src.apply --plan <plan> --execute --confirm")
        return 0

    log_path = os.path.join(log_dir, f"apply_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
    summary = apply_rows(service, results, log_path, execute=True, limit=args.limit)
    print(f"\nExecuted: {summary['executed']}  Failed: {summary['failed']}")
    print(f"Undo log: {log_path}")
    print("Restore with: python -m src.undo --log <that file> --execute --confirm")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
