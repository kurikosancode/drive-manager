"""Rename/sort existing Drive files from an inventory snapshot.

Metadata-only operations (files.update name/parents): no downloads or
re-uploads. Plan is dry-run by default from the latest inventory CSV;
execute applies renames/moves in parallel and writes an undo-style
JSONL log (old/new names + parents) under logs/.

Usage:
    python3 -m src.drive_sort plan --inventory reports/<acct>/inventory_<d>.csv \
        --account Kurikooo --root Ringo/Anime --pattern category-date --by-year
    python3 -m src.drive_sort execute --plan <csv> --execute --confirm
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import threading
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

FIELDS = ["account_id", "file_id", "current_path", "current_name",
          "current_parent_path", "desired_name", "desired_parent_path",
          "size_bytes", "category"]
PATTERNS = ("original", "date", "category-date", "sequential")
FOLDER_MIME = "application/vnd.google-apps.folder"


def _parse_dt(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def drive_row_date(row):
    """Date for a Drive inventory row: createdTime, modifiedTime, then
    filename patterns (YYYYMMDD / YYYY-MM-DD / epoch-ms/s)."""
    for key in ("createdTime", "modifiedTime"):
        parsed = _parse_dt(row.get(key))
        if parsed:
            return parsed
    name = row.get("name") or ""
    m = re.search(r"(20\d{2})(\d{2})(\d{2})", name)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    m = re.search(r"(20\d{2})-(\d{2})-(\d{2})", name)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    stem = os.path.splitext(name)[0]
    if re.fullmatch(r"\d{13}", stem):
        try:
            return datetime.fromtimestamp(int(stem) / 1000).date()
        except (OSError, OverflowError, ValueError):
            pass
    elif re.fullmatch(r"\d{10}", stem):
        try:
            return datetime.fromtimestamp(int(stem)).date()
        except (OSError, OverflowError, ValueError):
            pass
    return None


def build_sort_plan(rows, account, root, pattern="category-date",
                    by_year=False, by_month=False, include_shared=False):
    """Changed rows only (action implied). Rows are inventory dicts."""
    root = str(root or "").strip().strip("/")
    if not root:
        raise ValueError("root folder is required")
    category = root.split("/")[-1] or "File"
    counters = {}
    plan = []
    skipped = 0
    for row in sorted(rows, key=lambda r: (r.get("path") or "")):
        if account and str(row.get("account_id") or "") != str(account):
            continue
        if (row.get("mimeType") or "") == FOLDER_MIME:
            continue
        if not include_shared and str(row.get("is_owned") or "").lower() in ("false", "0"):
            continue
        path = str(row.get("path") or "").lstrip("/")
        if path != root and not path.startswith(root + "/"):
            continue
        rel = path[len(root):].lstrip("/")
        if not rel:
            continue
        rel_parent = os.path.dirname(rel)
        current_parent = os.path.dirname(path)
        every = drive_row_date(row)
        day = every or date.today()
        key = (row.get("account_id"), root, category)
        counters[key] = counters.get(key, 0) + 1
        fname = row.get("name") or os.path.basename(path)
        if pattern == "date":
            desired_name = f"{day:%Y-%m-%d}_{fname}"
        elif pattern == "category-date":
            desired_name = f"{category}_{day:%Y-%m-%d}_{fname}"
        elif pattern == "sequential":
            desired_name = f"{category}_{counters[key]:03d}_{fname}"
        else:
            desired_name = fname
        parent_parts = [root]
        if by_year:
            parent_parts.append(str(day.year))
        if by_month:
            parent_parts.append(f"{day.month:02d}")
        if rel_parent and rel_parent != ".":
            parent_parts.append(rel_parent.replace(os.sep, "/"))
        desired_parent = "/".join(parent_parts)
        if desired_name == fname and desired_parent == current_parent:
            skipped += 1
            continue
        plan.append({
            "account_id": row.get("account_id") or account,
            "file_id": row.get("id") or "",
            "current_path": path,
            "current_name": fname,
            "current_parent_path": current_parent,
            "desired_name": desired_name,
            "desired_parent_path": desired_parent,
            "size_bytes": row.get("size_int") or "",
            "category": category,
        })
    summary = {"changed": len(plan), "skipped": skipped,
               "total_in_root": len(plan) + skipped}
    return plan, summary


def write_sort_plan(rows, summary, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"drive_sort_plan_{when}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    md_path = os.path.join(output_dir, f"drive_sort_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# Drive Sort Plan (dry-run) - {when}\n\n")
        f.write(f"- Changed: **{summary.get('changed', len(rows))}**\n")
        f.write(f"- Already correct (skipped): {summary.get('skipped', 0)}\n\n")
        targets = Counter((r["account_id"], r["desired_parent_path"]) for r in rows)
        for (acct, folder), n in sorted(targets.items()):
            f.write(f"- `{acct}` `{folder}/`: {n} files\n")
        f.write("\nExecute: python3 -m src.drive_sort execute --plan <csv> "
                "--execute --confirm\n")
    return csv_path, md_path


def execute_sort_plan(rows, service_factory, workers=4):
    """Apply renames/moves in parallel. service_factory(account) must
    return a fresh Drive service (called once per worker thread)."""
    from .apply import _execute_with_retry
    from .ringo_bridge import _ensure_path, _find_path_ids_anywhere

    # Resolve/create desired parent folders serially (main thread services).
    main_svcs = {}
    folder_cache = {}

    def main_svc(account):
        if account not in main_svcs:
            main_svcs[account] = service_factory(account)
        return main_svcs[account]

    desired_pid = {}
    for r in rows:
        key = (r["account_id"], r["desired_parent_path"])
        if key in desired_pid:
            continue
        svc = main_svc(r["account_id"])
        ids = _find_path_ids_anywhere(svc, r["desired_parent_path"])
        if ids:
            walked = []
            for seg, fid in zip(
                    [s for s in str(r["desired_parent_path"]).split("/") if s.strip()], ids):
                walked.append(seg.strip())
                folder_cache["/".join(walked)] = fid
            desired_pid[key] = ids[-1]
        else:
            desired_pid[key] = _ensure_path(svc, r["desired_parent_path"], folder_cache)

    # Resolve current parent ids once (serially) instead of per job.
    current_pid = {}
    for r in rows:
        key = (r["account_id"], r["current_parent_path"])
        if key in current_pid:
            continue
        ids = _find_path_ids_anywhere(main_svc(r["account_id"]),
                                      r["current_parent_path"]) \
            if r["current_parent_path"] else None
        current_pid[key] = ids[-1] if ids else None

    thread_local = threading.local()

    def thread_svc(account):
        svcs = getattr(thread_local, "services", None)
        if svcs is None:
            svcs = thread_local.services = {}
        if account not in svcs:
            svcs[account] = service_factory(account)
        return svcs[account]

    def _job(row):
        svc = thread_svc(row["account_id"])
        # Capability preflight: shared originals need Editor (canRename/
        # canEdit); Viewer shares are skipped with an error, never forced.
        caps = _execute_with_retry(lambda: svc.files().get(
            fileId=row["file_id"], fields="capabilities(canEdit,canRename)"))
        cap = (caps or {}).get("capabilities") or {}
        if cap.get("canEdit") is False and cap.get("canRename") is False:
            raise PermissionError(
                f"no edit permission on {row['current_path']} (Viewer share?)")
        new_pid = desired_pid[(row["account_id"], row["desired_parent_path"])]
        old_pid = current_pid.get((row["account_id"], row["current_parent_path"]))
        extra = {}
        if new_pid and new_pid != old_pid:
            extra["addParents"] = new_pid
            if old_pid:
                extra["removeParents"] = old_pid
        _execute_with_retry(lambda: svc.files().update(
            fileId=row["file_id"], body={"name": row["desired_name"]}, **extra))
        return {**row, "old_parent_id": old_pid, "new_parent_id": new_pid,
                "event": "renamed",
                "ts": datetime.now(timezone.utc).isoformat()}

    from concurrent.futures import ThreadPoolExecutor, as_completed
    renamed = errors = 0
    entries = []
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, int(workers or 1))) as pool:
        futures = [pool.submit(_job, r) for r in rows]
        for fut in as_completed(futures):
            done += 1
            try:
                entries.append(fut.result())
                renamed += 1
            except Exception as exc:
                errors += 1
                print(f"  FAILED sort: {str(exc)[:300]}", flush=True)
            print(f"progress {done}/{len(rows)} sorting", flush=True)
    return renamed, errors, entries


def _plan_mode(args):
    with open(args.inventory, newline="", encoding="utf-8") as f:
        inv_rows = list(csv.DictReader(f))
    rows, summary = build_sort_plan(
        inv_rows, args.account, args.root, pattern=args.pattern,
        by_year=bool(args.by_year), by_month=bool(args.by_month),
        include_shared=bool(getattr(args, "include_shared", False)))
    csv_path, md_path = write_sort_plan(rows, summary, args.output_dir)
    print(f"Sort plan: {summary['changed']} to change, "
          f"{summary['skipped']} already correct")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


def _execute_mode(args):
    if not (args.execute and args.confirm):
        print("Refusing to execute: pass BOTH --execute and --confirm.")
        return 2
    if not args.plan or not os.path.exists(args.plan):
        print("No sort plan CSV found. Run plan first.")
        return 2
    with open(args.plan, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    from .auth import FULL_SCOPE, get_service_for_account

    def factory(account):
        return get_service_for_account(
            account, scopes=[FULL_SCOPE], config_path=args.config)

    renamed, errors, entries = execute_sort_plan(rows, factory,
                                                  workers=args.workers)
    os.makedirs(args.log_dir, exist_ok=True)
    log_path = os.path.join(
        args.log_dir, f"drive_sort_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
    with open(log_path, "w", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")
    print(f"SORT_TOTAL renamed={renamed} errors={errors}")
    print(f"Log: {log_path}")
    return 0 if errors == 0 else 1


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Rename/sort existing Drive files (metadata only)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="Build a sort plan from an inventory CSV")
    p.add_argument("--inventory", required=True)
    p.add_argument("--account", required=True)
    p.add_argument("--root", required=True, help="Drive folder path, e.g. Ringo/Anime")
    p.add_argument("--pattern", choices=list(PATTERNS), default="category-date")
    p.add_argument("--by-year", action="store_true")
    p.add_argument("--by-month", action="store_true")
    p.add_argument("--include-shared", action="store_true",
                   help="Include shared-with-me files (Editor permission required at execute)")
    p.add_argument("--output-dir", default="reports")
    e = sub.add_parser("execute", help="Execute a sort plan")
    e.add_argument("--plan", required=True)
    e.add_argument("--config", default="config.yaml")
    e.add_argument("--log-dir", default="logs")
    e.add_argument("--workers", type=int, default=4)
    e.add_argument("--execute", action="store_true")
    e.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)
    return _plan_mode(args) if args.cmd == "plan" else _execute_mode(args)


if __name__ == "__main__":
    raise SystemExit(main())
