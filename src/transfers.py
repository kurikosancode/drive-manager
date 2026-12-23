"""Phase 2 executor: apply a routing transfer plan across accounts.

Safety model mirrors src.apply: dry-run verification by default
(read-only scope, nothing changed), --execute and --confirm both
required, per-row JSONL log (pending + completion) for undo.

Cross-account copy/move is download -> upload -> verify size/md5 ->
only then trash the source (move only). A copy that fails verification
is trashed again best-effort; the source is never touched first.
Same-account moves/copies use native Drive parent updates / copy.
Shortcuts create a Drive shortcut on the target account.
Google-native files are review rows in the plan and never executed here.

Usage:
    python3 -m src.transfers                      # verify only
    python3 -m src.transfers --execute --confirm  # latest transfer plan
    python3 -m src.transfers --plan <csv> --execute --confirm --limit 5
"""
import argparse
import csv
import glob
import json
import os
import tempfile
from datetime import datetime, timezone

from .apply import _execute_with_retry, _is_at_root, _move_file, _resolve_root_id, _safe
from .auth import FULL_SCOPE, READONLY_SCOPE, MissingCredentialsError, get_service_for_account
from .classify import FOLDER_MIME

SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
ACTIONS = {"copy", "move", "shortcut"}
_GET_FIELDS = ("id,name,mimeType,size,md5Checksum,trashed,parents,"
               "capabilities(canTrash,canDownload,canEdit)")


class _VerifyMismatch(Exception):
    pass


def _ts():
    return datetime.now(timezone.utc).isoformat()


def _esc(name):
    return str(name).replace("'", "\\'")


def _find_folder(service, name, parent_id=None):
    q = f"name = '{_esc(name)}' and mimeType = '{FOLDER_MIME}' and trashed = false"
    if parent_id:
        q += f" and '{parent_id}' in parents"
    resp = _execute_with_retry(lambda: service.files().list(
        q=q, spaces="drive", corpora="user", supportsAllDrives=False,
        includeItemsFromAllDrives=False, fields="files(id,name,parents)", pageSize=20))
    files = resp.get("files", [])
    if parent_id:
        return files[0]["id"] if files else None
    root_id = _resolve_root_id(service)
    for f in files:
        if _is_at_root(f.get("parents") or [], root_id):
            return f["id"]
    return None


def _find_path(service, path):
    """Existing folder id for a slash path, or None (read-only check)."""
    parent = None
    for seg in [s for s in str(path or "").split("/") if s.strip()]:
        parent = _find_folder(service, seg.strip(), parent)
        if not parent:
            return None
    return parent


def _ensure_path(service, path, cache):
    """Find-or-create nested target folder path; returns leaf folder id."""
    parent = None
    walked = []
    for seg in [s for s in str(path or "").split("/") if s.strip()]:
        seg = seg.strip()
        walked.append(seg)
        key = "/".join(walked)
        if key in cache:
            parent = cache[key]
            continue
        found = _find_folder(service, seg, parent)
        if not found:
            body = {"name": seg, "mimeType": FOLDER_MIME}
            if parent:
                body["parents"] = [parent]
            found = _execute_with_retry(
                lambda b=body: service.files().create(body=b, fields="id,name"))["id"]
            print(f"  created folder: {_safe(key)}", flush=True)
        cache[key] = found
        parent = found
    return parent


def _download_to_temp(service, file_id):
    """Download a binary file to a temp file (chunked, for large files)."""
    from googleapiclient.http import MediaIoBaseDownload

    fd, path = tempfile.mkstemp(prefix="drive_transfer_")
    try:
        with os.fdopen(fd, "wb") as fh:
            request = service.files().get_media(fileId=file_id)
            download = MediaIoBaseDownload(fh, request, chunksize=8 * 1024 * 1024)
            done = False
            while not done:
                _status, done = download.next_chunk()
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def _upload_from_temp(service, path, name, mime_type, parent_id):
    from googleapiclient.http import MediaIoBaseUpload

    with open(path, "rb") as fh:
        media = MediaIoBaseUpload(fh, mime_type or "application/octet-stream",
                                  resumable=True, chunksize=8 * 1024 * 1024)
        return _execute_with_retry(lambda: service.files().create(
            body={"name": name, "parents": [parent_id]}, media_body=media,
            fields="id,name,size,md5Checksum"))


def verify_transfer(get_service, row):
    """Check one actionable row live. Returns (status, reason, src_meta)."""
    src_account = row.get("src_account") or ""
    same_account = src_account.lower() == (row.get("target_account") or "").lower()
    try:
        src_svc = get_service(src_account)
        live = _execute_with_retry(lambda: src_svc.files().get(
            fileId=row.get("file_id"), fields=_GET_FIELDS))
    except Exception as exc:
        return "missing", f"source lookup failed: {exc}", {}
    if live.get("trashed"):
        return "already_trashed", "source already in Trash", live
    if live.get("mimeType") == FOLDER_MIME:
        return "not_file", "source is a folder", live
    if row.get("file_name") and (live.get("name") or "") != row["file_name"]:
        return "name_mismatch", f"live name '{live.get('name')}' != planned '{row['file_name']}'", live
    caps = live.get("capabilities") or {}
    if row.get("action") == "move" and caps.get("canTrash") is False:
        return "not_trashable", "canTrash is False (likely owned by someone else)", live
    if row.get("action") == "copy" and not same_account and caps.get("canDownload") is False:
        return "not_downloadable", "canDownload is False", live
    if row.get("mimeType", "").startswith("application/vnd.google-apps."):
        return "needs_export", "Google-native file cannot be byte-copied", live
    # Target side: account must resolve; folder may legitimately not exist yet.
    try:
        dst_svc = get_service(row.get("target_account") or "")
    except Exception as exc:
        return "target_unavailable", f"target account lookup failed: {exc}", live
    existing = _find_path(dst_svc, row.get("target_folder") or "")
    note = "target folder exists" if existing else "target folder will be created"
    return "ok", f"verified; {note}", live


def _verify_uploaded(dst_svc, dst_id, expected_size, expected_md5):
    meta = _execute_with_retry(lambda: dst_svc.files().get(
        fileId=dst_id, fields="id,size,md5Checksum"))
    try:
        size = int(meta.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if expected_size and size != expected_size:
        raise _VerifyMismatch(f"size mismatch: uploaded {size} != expected {expected_size}")
    if expected_md5 and meta.get("md5Checksum") and meta["md5Checksum"] != expected_md5:
        raise _VerifyMismatch("md5 mismatch after upload")
    return meta


def execute_transfer(src_svc, dst_svc, row, src_meta, emit, folder_cache=None):
    """Execute one verified row. emit(entry) persists each log record.
    Returns True on completed."""
    folder_cache = folder_cache if folder_cache is not None else {}
    same_account = (row.get("src_account") or "").lower() == \
        (row.get("target_account") or "").lower()
    entry = {
        "ts": _ts(), "kind": "transfer",
        "src_account": row.get("src_account"), "file_id": row.get("file_id"),
        "file_name": row.get("file_name"),
        "from_parents": (src_meta or {}).get("parents") or ["root"],
        "action": row.get("action"),
        "target_account": row.get("target_account"),
        "target_folder": row.get("target_folder"),
        "target_parent_id": None, "dst_file_id": None,
        "size_bytes": row.get("size_bytes"), "md5Checksum": row.get("md5Checksum"),
        "status": "pending",
    }
    emit(dict(entry))
    dst_id = None
    verified = False
    try:
        entry["target_parent_id"] = _ensure_path(
            dst_svc, row.get("target_folder") or "", folder_cache)
        fid = row.get("file_id")
        name = row.get("file_name") or (src_meta or {}).get("name") or ""
        if same_account and row.get("action") == "move":
            _move_file(dst_svc, fid, entry["from_parents"], entry["target_parent_id"])
            dst_id, verified = fid, True
        elif same_account and row.get("action") == "copy":
            created = _execute_with_retry(lambda: dst_svc.files().copy(
                fileId=fid, body={"name": name, "parents": [entry["target_parent_id"]]},
                fields="id,name,size,md5Checksum"))
            dst_id = created.get("id")
            _verify_uploaded(dst_svc, dst_id, _int_or_zero(row.get("size_bytes")),
                             row.get("md5Checksum") or "")
            verified = True
        elif row.get("action") == "shortcut":
            created = _execute_with_retry(lambda: dst_svc.files().create(
                body={"name": name, "mimeType": SHORTCUT_MIME,
                      "shortcutDetails": {"targetId": fid},
                      "parents": [entry["target_parent_id"]]},
                fields="id,name"))
            dst_id, verified = created.get("id"), True
        else:  # cross-account copy/move: download -> upload -> verify -> (trash source)
            tmp = _download_to_temp(src_svc, fid)
            try:
                created = _upload_from_temp(
                    dst_svc, tmp, name, row.get("mimeType") or "", entry["target_parent_id"])
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            dst_id = created.get("id")
            _verify_uploaded(dst_svc, dst_id, _int_or_zero(row.get("size_bytes")),
                             row.get("md5Checksum") or "")
            verified = True
            if row.get("action") == "move":
                _execute_with_retry(lambda: src_svc.files().update(
                    fileId=fid, body={"trashed": True}))
        entry["dst_file_id"] = dst_id
        entry["status"] = "completed"
        print(f"  {_safe(entry['action'])}: {_safe(row.get('current_path'))} "
              f"[{row.get('src_account')}] -> [{row.get('target_account')}] "
              f"{_safe(row.get('target_folder'))}/", flush=True)
    except _VerifyMismatch as exc:
        entry["status"] = f"failed_verify: {_safe(exc)}"
        entry["dst_file_id"] = dst_id
        if dst_id and not same_account:
            try:  # never leave a bad copy behind; source untouched
                _execute_with_retry(lambda: dst_svc.files().update(
                    fileId=dst_id, body={"trashed": True}))
            except Exception:
                pass
        print(f"  FAILED VERIFY: {_safe(row.get('current_path'))}: {_safe(exc)}", flush=True)
    except Exception as exc:  # noqa: BLE001 - per-row failure, keep going
        entry["status"] = f"failed: {_safe(exc)}"
        entry["dst_file_id"] = dst_id
        print(f"  FAILED: {_safe(row.get('current_path'))}: {_safe(exc)}", flush=True)
    emit({**entry, "event": "complete"})
    return entry["status"] == "completed"


def _int_or_zero(v):
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def load_plan(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _latest_plan(output_dir):
    hits = sorted(glob.glob(os.path.join(output_dir, "transfer_plan_*.csv")))
    return hits[-1] if hits else None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Execute a routing transfer plan. Dry-run by default.")
    parser.add_argument("--plan", help="Transfer plan CSV (default: latest in reports/)")
    parser.add_argument("--output-dir", default="reports")
    parser.add_argument("--log-dir", default="logs")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--accounts", help="Account registry path (default: config accounts_path)")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--confirm", action="store_true", help="Required together with --execute")
    parser.add_argument("--limit", type=int, help="Only act on first N verified rows")
    args = parser.parse_args(argv)

    if args.execute and not args.confirm:
        print("Refusing to execute: pass BOTH --execute and --confirm.")
        return 2

    cfg = {"accounts_path": "accounts.yaml"}
    if os.path.exists(args.config):
        import yaml
        with open(args.config, encoding="utf-8") as f:
            cfg.update(yaml.safe_load(f) or {})
    accounts_path = args.accounts or cfg.get("accounts_path") or "accounts.yaml"

    plan_path = args.plan or _latest_plan(args.output_dir)
    if not plan_path or not os.path.exists(plan_path):
        print("No transfer plan CSV found. Run `python3 -m src.routing` first.")
        return 2
    all_rows = load_plan(plan_path)
    rows = [r for r in all_rows if (r.get("action") or "").strip() in ACTIONS]
    print(f"Plan: {plan_path}\nRows: {len(rows)} actionable "
          f"({len(all_rows) - len(rows)} review/skipped)\n")

    from .accounts import UnknownAccountError, load_registry

    registry = load_registry(accounts_path=accounts_path, config_path=args.config)
    for r in rows:
        for acct in (r.get("src_account"), r.get("target_account")):
            if acct and acct not in registry:
                print(f"Unknown account '{acct}' in plan (not in accounts.yaml).")
                return 2

    cache = {}

    def get_service(account):
        if account not in cache:
            scopes = [FULL_SCOPE] if args.execute else [READONLY_SCOPE]
            cache[account] = get_service_for_account(
                account, scopes=scopes,
                accounts_path=accounts_path, config_path=args.config)
        return cache[account]

    try:  # fail fast with setup instructions instead of per-row errors
        for acct in sorted({r.get("src_account") for r in rows}
                           | {r.get("target_account") for r in rows}):
            if acct:
                get_service(acct)
    except MissingCredentialsError as exc:
        print(str(exc))
        return 2

    mode = "EXECUTE" if args.execute else "DRY-RUN verification"
    print(f"[{mode}] Verifying {len(rows)} rows against live Drive...")
    results = []
    for i, row in enumerate(rows, 1):
        status, reason, meta = verify_transfer(get_service, row)
        results.append({**row, "verify_status": status, "reason": reason, "_src_meta": meta})
        if i % 50 == 0:
            print(f"  verified {i}/{len(rows)}...", flush=True)
    from collections import Counter

    counts = Counter(r["verify_status"] for r in results)
    print("\nVerification results:")
    for status, n in counts.most_common():
        print(f"  {status}: {n}")

    os.makedirs(args.log_dir, exist_ok=True)
    verify_log = os.path.join(
        args.log_dir, f"verify_transfer_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
    with open(verify_log, "w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps({k: v for k, v in r.items() if k != "_src_meta"}) + "\n")

    targets = [r for r in results if r["verify_status"] == "ok"]
    if args.limit is not None:
        targets = targets[:args.limit]
    if not args.execute:
        print(f"\nDry-run only - nothing changed. Verification log: {verify_log}")
        print("To execute: python3 -m src.transfers --plan <plan> --execute --confirm")
        return 0

    cache.clear()  # execution needs fresh FULL-scope services

    def get_service_exec(account):
        if account not in cache:
            cache[account] = get_service_for_account(
                account, scopes=[FULL_SCOPE],
                accounts_path=accounts_path, config_path=args.config)
        return cache[account]

    log_path = os.path.join(
        args.log_dir, f"transfer_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
    executed = failed = 0
    folder_cache = {}
    with open(log_path, "a", encoding="utf-8") as log:
        def emit(entry):
            log.write(json.dumps(entry) + "\n")
            log.flush()

        for row in targets:
            try:
                src_svc = get_service_exec(row.get("src_account"))
                dst_svc = get_service_exec(row.get("target_account"))
            except Exception as exc:
                emit({**row, "kind": "transfer", "status": f"failed: {_safe(exc)}",
                      "event": "complete"})
                failed += 1
                print(f"  FAILED (auth): {_safe(row.get('current_path'))}: {_safe(exc)}", flush=True)
                continue
            if execute_transfer(src_svc, dst_svc, row, row.get("_src_meta"), emit, folder_cache):
                executed += 1
            else:
                failed += 1
    print(f"\nExecuted: {executed}  Failed: {failed}")
    print(f"Transfer log: {log_path}")
    print(f"Undo with: python3 -m src.undo --log {log_path} --execute --confirm")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
