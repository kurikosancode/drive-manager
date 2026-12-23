"""Shared-folder shortcut mirrors (Phase 4).

Plan mode (default): from an inventory cache, propose mirroring each
owned-by-someone-else TOP-LEVEL folder ("shared with me") as a Drive
shortcut inside a topic folder on your own drive. Originals are never
moved - a shortcut is a pointer living on your account.

Executor mode (--plan): verify-only by default; --execute --confirm
creates the shortcuts (skipping ones that already mirror the same
source) and writes a pending/completed JSONL log that src.undo can
reverse (trashes only shortcuts this run created).

Usage:
    python3 -m src.shortcuts --input-json <cache> --output-dir reports/<acct>
    python3 -m src.shortcuts --plan reports/<acct>/shortcuts_plan_<date>.csv
    python3 -m src.shortcuts --plan <csv> --execute --confirm
"""
import argparse
import csv
import glob
import json
import os
from datetime import date, datetime, timezone

from .apply import _execute_with_retry, _safe
from .classify import FOLDER_MIME
from .topics import REVIEW_TOPIC, load_topic_rules, match_topic
from .transfers import SHORTCUT_MIME, _ensure_path, _find_path

FIELDS = ["action", "src_account", "folder_id", "file_id", "file_name",
          "folder_path", "current_path", "topic", "target_folder",
          "file_count", "size_bytes", "reason"]


# ------------------------------------------------------------------- plan
def build_shortcut_plan(enriched, folder_stats, overrides, topics, account_id="main"):
    stats_by_id = {s["folder_id"]: s for s in folder_stats}
    rows = []
    for r in enriched:
        if r["category"] != "Folder" or r.get("is_owned", True):
            continue  # shared-with-me top-level folders only
        path = r.get("path") or ""
        if "/" in path:
            continue
        stats = stats_by_id.get(r["id"], {"file_count": 0, "size_bytes": 0})
        topic, reason = match_topic(r["name"], overrides, topics)
        rows.append({
            "action": "review" if topic == REVIEW_TOPIC else "shortcut_proposed",
            "src_account": r.get("account_id") or account_id,
            "folder_id": r["id"], "file_id": r["id"],
            "file_name": r["name"], "folder_path": path, "current_path": path,
            "topic": topic, "target_folder": topic,
            "file_count": stats["file_count"], "size_bytes": stats["size_bytes"],
            "reason": f"mirror shared folder as shortcut into {topic}/; {reason}",
        })
    rows.sort(key=lambda x: (x["target_folder"], x["folder_path"]))
    return rows


def write_plan(rows, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"shortcuts_plan_{when}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    md_path = os.path.join(output_dir, f"shortcuts_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# Shared-Folder Shortcut Mirrors Plan (dry-run) - {when}\n\n")
        f.write(f"- Proposed shortcuts: {sum(1 for r in rows if r['action'] == 'shortcut_proposed')}\n")
        f.write(f"- Review-only: {sum(1 for r in rows if r['action'] == 'review')}\n\n")
        for r in rows:
            f.write(f"- [{r['action']}] `{r['folder_path']}` -> `{r['target_folder']}/` "
                    f"({r['file_count']} files inside; {r['reason']})\n")
        f.write("\nExecute: python3 -m src.shortcuts --plan <csv> --execute --confirm\n")
        f.write("Undo:    python3 -m src.undo --log <shortcut log> --execute --confirm\n")
    return csv_path, md_path


# --------------------------------------------------------------- executor
def _list_children(service, parent_id):
    out = []
    token = None
    while True:
        resp = _execute_with_retry(lambda tok=token: service.files().list(
            q=f"'{parent_id}' in parents and trashed = false",
            fields="nextPageToken,files(id,name,mimeType,shortcutDetails(targetId))",
            pageToken=tok, pageSize=1000))
        out.extend(resp.get("files", []))
        token = resp.get("nextPageToken")
        if not token:
            return out


def verify_shortcut(service, row):
    """(status, reason, live_meta) for one shortcut row (read-only)."""
    try:
        live = _execute_with_retry(lambda: service.files().get(
            fileId=row.get("folder_id"),
            fields="id,name,mimeType,trashed"))
    except Exception as exc:
        return "missing", f"lookup failed: {exc}", {}
    if live.get("trashed"):
        return "already_trashed", "source folder in Trash", live
    if live.get("mimeType") != FOLDER_MIME:
        return "not_folder", f"mimeType is {live.get('mimeType')}", live
    if row.get("file_name") and (live.get("name") or "") != row["file_name"]:
        return "name_mismatch", f"live name '{live.get('name')}' != planned '{row['file_name']}'", live
    parent = _find_path(service, row.get("target_folder") or "")
    if parent:
        existing = _list_children(service, parent)
        if any((c.get("shortcutDetails") or {}).get("targetId") == row.get("folder_id")
               for c in existing):
            return "ok", "verified; shortcut already exists (will skip)", live
        return "ok", "verified; target folder exists", live
    return "ok", "verified; target folder will be created", live


def execute_shortcut(service, row, emit, folder_cache=None):
    """Create one shortcut mirror. Returns True when completed/skipped."""
    folder_cache = folder_cache if folder_cache is not None else {}
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(), "kind": "shortcut_mirror",
        "src_account": row.get("src_account"), "folder_id": row.get("folder_id"),
        "file_name": row.get("file_name"),
        "target_folder": row.get("target_folder"), "target_parent_id": None,
        "dst_file_id": None, "created_by_run": False, "status": "pending",
    }
    emit(dict(entry))
    try:
        parent_id = _ensure_path(service, row.get("target_folder") or "", folder_cache)
        entry["target_parent_id"] = parent_id
        children = _list_children(service, parent_id)
        for c in children:
            if (c.get("shortcutDetails") or {}).get("targetId") == row.get("folder_id"):
                entry.update(dst_file_id=c["id"], created_by_run=False, skipped_existing=True)
                entry["status"] = "completed"
                print(f"  skipped (already mirrored): {_safe(row.get('folder_path'))}", flush=True)
                emit({**entry, "event": "complete"})
                return True
        names = {c["name"] for c in children}
        name = row.get("file_name") or ""
        candidate = name
        if candidate in names:
            candidate = f"{name} (shortcut)"
            i = 2
            while candidate in names:
                candidate = f"{name} (shortcut {i})"
                i += 1
        created = _execute_with_retry(lambda: service.files().create(
            body={"name": candidate, "mimeType": SHORTCUT_MIME,
                  "shortcutDetails": {"targetId": row.get("folder_id")},
                  "parents": [parent_id]}, fields="id,name"))
        entry.update(dst_file_id=created.get("id"), created_by_run=True,
                     uploaded_name=candidate, status="completed")
        print(f"  shortcut: {_safe(row.get('folder_path'))} -> "
              f"{_safe(row.get('target_folder'))}/{_safe(candidate)}", flush=True)
    except Exception as exc:  # noqa: BLE001 - per-row failure, keep going
        entry["status"] = f"failed: {_safe(exc)}"
        print(f"  FAILED: {_safe(row.get('folder_path'))}: {_safe(exc)}", flush=True)
    emit({**entry, "event": "complete"})
    return entry["status"] == "completed"


def _execute_mode(args):
    from .auth import FULL_SCOPE, READONLY_SCOPE, MissingCredentialsError, get_service_for_account

    if args.execute and not args.confirm:
        print("Refusing to execute: pass BOTH --execute and --confirm.")
        return 2
    if not args.plan or not os.path.exists(args.plan):
        print("No shortcuts plan CSV found. Run the planner first.")
        return 2
    with open(args.plan, newline="", encoding="utf-8") as f:
        all_rows = list(csv.DictReader(f))
    rows = [r for r in all_rows if (r.get("action") or "").strip() == "shortcut_proposed"]
    print(f"Plan: {args.plan}\nRows: {len(rows)} shortcuts "
          f"({len(all_rows) - len(rows)} review/skipped)\n")
    accounts = sorted({r.get("src_account") for r in rows if r.get("src_account")})
    if args.account:
        accounts = [args.account]
    if len(accounts) != 1:
        print(f"Plan must belong to exactly one account (found: {accounts or '(none)'}). "
              "Pass --account to override.")
        return 2
    account = accounts[0]
    scopes = [FULL_SCOPE] if args.execute else [READONLY_SCOPE]
    try:
        service = get_service_for_account(
            account, scopes=scopes,
            accounts_path=args.accounts or "accounts.yaml", config_path=args.config)
    except MissingCredentialsError as exc:
        print(str(exc))
        return 2
    except Exception as exc:
        print(f"Unknown/unavailable account '{account}': {exc}")
        return 2

    print("Verifying rows...")
    results = []
    for r in rows:
        status, reason, _meta = verify_shortcut(service, r)
        results.append({**r, "verify_status": status, "reason": reason})
    from collections import Counter
    print("Verification:", dict(Counter(r["verify_status"] for r in results)))

    os.makedirs(args.log_dir, exist_ok=True)
    verify_log = os.path.join(
        args.log_dir, f"verify_shortcuts_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
    with open(verify_log, "w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r) + "\n")
    targets = [r for r in results if r["verify_status"] == "ok"]
    if args.limit is not None:
        targets = targets[:args.limit]
    if not args.execute:
        print(f"\nDry-run only - nothing created. Verification log: {verify_log}")
        return 0

    log_path = os.path.join(
        args.log_dir, f"shortcut_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
    executed = failed = 0
    folder_cache = {}
    with open(log_path, "a", encoding="utf-8") as log:
        def emit(entry):
            log.write(json.dumps(entry) + "\n")
            log.flush()

        for r in targets:
            if execute_shortcut(service, r, emit, folder_cache):
                executed += 1
            else:
                failed += 1
    print(f"\nCompleted: {executed}  Failed: {failed}")
    print(f"Log: {log_path}")
    print(f"Undo: python3 -m src.undo --log {log_path} --execute --confirm")
    return 0 if failed == 0 else 1


# -------------------------------------------------------------------- CLI
def main(argv=None):
    parser = argparse.ArgumentParser(description="Shared-folder shortcut mirrors (plan + execute modes)")
    parser.add_argument("--input-json", help="Inventory cache (planner mode)")
    parser.add_argument("--plan", help="Shortcuts plan CSV (executor mode)")
    parser.add_argument("--output-dir", default="reports")
    parser.add_argument("--log-dir", default="logs")
    parser.add_argument("--account", help="Account (executor override / planner stamp)")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--accounts")
    parser.add_argument("--topics", help="topics.yaml path (default: project topics.yaml)")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args(argv)

    if args.plan or args.execute:
        return _execute_mode(args)

    from .classify import load_rules
    from .inventory import analyze

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    input_path = args.input_json
    if not input_path:
        hits = sorted(glob.glob(os.path.join(args.output_dir, "inventory_*.json")))
        input_path = hits[-1] if hits else None
    if not input_path or not os.path.exists(input_path):
        print("No inventory cache found. Run an audit first.")
        return 2
    with open(input_path, encoding="utf-8") as f:
        data = json.load(f)
    files = data["files"] if isinstance(data, dict) else data
    categories = load_rules(os.path.join(root, "rules.yaml"))
    analysis = analyze(files, categories,
                       account_id=args.account or next(
                           (f.get("account_id") for f in files if f.get("account_id")), "main"))
    overrides, topics = load_topic_rules(args.topics or os.path.join(root, "topics.yaml"))
    rows = build_shortcut_plan(analysis["enriched_files"], analysis["folder_stats"],
                               overrides, topics, account_id=analysis["account_id"])
    csv_path, md_path = write_plan(rows, args.output_dir)
    print(f"Shared top-level folders: {len(rows)} "
          f"({sum(1 for r in rows if r['action'] == 'shortcut_proposed')} proposed shortcuts)")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
