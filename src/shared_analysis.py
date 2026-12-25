"""Analyze a Drive folder (owned or shared) and plan a simplification.

Read-only analysis from an inventory CSV (counts/sizes by owner, type,
year; exact duplicates by md5+size; empty folders; similar-name folder
clusters; loose files), then a previewable simplify plan:

- trash exact-duplicate extras (keeper = owned first, then newest)
- merge similar-name folders into the canonical folder (move files)
- rename folders to cleaned names (strip " (1)"/" - Copy", tidy case)
- optionally group loose root files into <Year>/ subfolders

Execute applies metadata-only updates (rename/move/trash) in parallel
with per-file capability checks, writes an undo JSONL log, and emits a
Markdown organization report (also uploadable into the folder itself).
Shared (other-owned) rows are included only with include_shared=True
(Editor permission is capability-checked again at execute time).

Usage:
    python3 -m src.shared_analysis plan --inventory <csv> --account <a> \
        --root "SharedTeam/Anime" [--include-shared] [--by-year] \
        [--manual-folder "Path=Destination" ...]
    python3 -m src.shared_analysis execute --plan <csv> --execute --confirm \
        [--upload-report]
"""

from __future__ import annotations

import argparse
import csv
import difflib
import json
import os
import re
import threading
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from .drive_sort import drive_row_date
from .ringo_bridge import _file_date

FOLDER_MIME = "application/vnd.google-apps.folder"
FIELDS = ["action", "account_id", "file_id", "current_path", "current_name",
          "current_parent_path", "desired_name", "desired_parent_path",
          "keeper_path", "reason"]


def _is_shared(row):
    return str(row.get("is_owned") or "").lower() in ("false", "0")


def _norm_folder_name(name):
    cleaned = re.sub(r"\s*\(\d+\)\s*$", "", str(name or "")).strip()
    cleaned = re.sub(r"\s*-\s*copy\s*$", "", cleaned, flags=re.I).strip()
    cleaned = cleaned.replace("_", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned.isupper() or cleaned.islower():
        cleaned = cleaned.title()
    return cleaned or str(name)


def _analyze(rows, root):
    """Report data for everything under root (paths are inventory paths)."""
    root = str(root or "").strip().strip("/")
    under = [r for r in rows
             if str(r.get("path") or "").lstrip("/") == root
             or str(r.get("path") or "").lstrip("/").startswith(root + "/")]
    files = [r for r in under if (r.get("mimeType") or "") != FOLDER_MIME]
    folders = [r for r in under if (r.get("mimeType") or "") == FOLDER_MIME]

    def _size(r):
        try:
            return int(r.get("size_int") or 0)
        except (TypeError, ValueError):
            return 0

    by_owner = Counter()
    by_type = Counter()
    by_year = Counter()
    for r in files:
        by_owner[(r.get("owner_email") or "(unknown)")] += 1
        cat = str(r.get("category") or "Other")
        by_type[cat] += 1
        day = drive_row_date(r)
        by_year[str(day.year) if day else "(no date)"] += 1

    # Exact duplicates by md5+size (Drive provides md5 for non-Google files).
    dup_groups = defaultdict(list)
    for r in files:
        md5 = str(r.get("md5Checksum") or "")
        if md5 and _size(r) > 0:
            dup_groups[(md5, _size(r))].append(r)
    exact_dups = [g for g in dup_groups.values() if len(g) > 1]

    # Empty folders: folder rows with no file descendant.
    file_parents = set()
    for r in files:
        path = str(r.get("path") or "").lstrip("/")
        parent = os.path.dirname(path)
        while parent and parent != ".":
            file_parents.add(parent)
            parent = os.path.dirname(parent)
    empty_folders = [f for f in folders
                     if str(f.get("path") or "").lstrip("/") not in file_parents]

    # Similar-name folder clusters within the same parent.
    by_parent = defaultdict(list)
    for f in folders:
        path = str(f.get("path") or "").lstrip("/")
        by_parent[os.path.dirname(path)].append(f)
    clusters = []
    for parent, sibs in by_parent.items():
        used = set()
        for i, a in enumerate(sibs):
            if a["id"] in used:
                continue
            group = [a]
            na = _norm_folder_name(a.get("name") or "").lower()
            for b in sibs[i + 1:]:
                nb = _norm_folder_name(b.get("name") or "").lower()
                if na == nb or difflib.SequenceMatcher(None, na, nb).ratio() >= 0.85:
                    group.append(b)
                    used.add(b["id"])
            if len(group) > 1:
                clusters.append({"parent": parent, "folders": group})
                used.add(a["id"])

    loose = [r for r in files
             if os.path.dirname(str(r.get("path") or "").lstrip("/")) == root]
    return {
        "root": root, "file_count": len(files), "folder_count": len(folders),
        "total_size": sum(_size(r) for r in files),
        "shared_count": sum(1 for r in files if _is_shared(r)),
        "by_owner": dict(by_owner), "by_type": dict(by_type),
        "by_year": dict(sorted(by_year.items())),
        "exact_duplicate_groups": len(exact_dups),
        "exact_duplicate_files": sum(len(g) - 1 for g in exact_dups),
        "empty_folders": len(empty_folders),
        "similar_clusters": len(clusters),
        "loose_files": len(loose),
        "_exact_dups": exact_dups,
        "_clusters": clusters,
        "_empty": empty_folders,
        "_loose": loose,
        "_folders": folders,
        "_files": files,
    }


def build_simplify_plan(rows, account, root, include_shared=False,
                        by_year=False, manual_map=None):
    """Previewable actions: trash_file / move_file / rename_folder / trash_folder."""
    root = str(root or "").strip().strip("/")
    manual_map = {str(k).strip("/"): str(v).strip("/")
                  for k, v in (manual_map or {}).items()}
    analysis = _analyze(rows, root)
    files = analysis["_files"]
    if not include_shared:
        files = [r for r in files if not _is_shared(r)]
    file_ids = {id(r) for r in files}
    planned = {}  # file_id -> row (first action wins; renames applied after)

    def _row(r, action, desired_name, desired_parent, reason, keeper=""):
        return {
            "action": action, "account_id": r.get("account_id") or account,
            "file_id": r.get("id") or "", "current_path": r.get("path") or "",
            "current_name": r.get("name") or "",
            "current_parent_path": os.path.dirname(str(r.get("path") or "").lstrip("/")),
            "desired_name": desired_name,
            "desired_parent_path": desired_parent,
            "keeper_path": keeper, "reason": reason,
        }

    def _dest_parent(r):
        path = str(r.get("path") or "").lstrip("/")
        for src_root, dest_root in sorted(manual_map.items(),
                                          key=lambda kv: -len(kv[0])):
            if path == src_root or path.startswith(src_root + "/"):
                rel = path[len(src_root):].lstrip("/")
                parent = os.path.join(dest_root, os.path.dirname(rel)) \
                    if os.path.dirname(rel) else dest_root
                return parent.replace(os.sep, "/")
        parent = os.path.dirname(path)
        if by_year:
            day = drive_row_date(r)
            if day:
                parent = f"{parent}/{day.year}" if parent else str(day.year)
        return parent

    actions = []

    # 1) Exact duplicates -> trash extras (keeper: owned, newest, shortest path).
    for group in analysis["_exact_dups"]:
        members = [r for r in group if id(r) in file_ids]
        if len(members) < 2:
            continue
        members.sort(key=lambda r: (not _is_shared(r),
                                    str(r.get("modifiedTime") or "") > "",
                                    str(r.get("modifiedTime") or ""),
                                    len(str(r.get("path") or ""))), reverse=True)
        keeper = members[0]
        for extra in members[1:]:
            actions.append(_row(
                extra, "trash_file", extra.get("name") or "",
                os.path.dirname(str(extra.get("path") or "")),
                f"exact duplicate (md5+size) of keeper {keeper.get('path')}",
                keeper=str(keeper.get("path") or "")))
            planned[extra.get("id")] = True

    # 2) Similar-name folder clusters -> move files to canonical folder.
    folder_by_path = {str(f.get("path") or "").lstrip("/"): f
                      for f in analysis["_folders"]}

    def _folder_stats(folder_id):
        prefix = str(folder_by_path.get(folder_id, {}).get("path") or "")
        return prefix

    for cluster in analysis["_clusters"]:
        sibs = [f for f in cluster["folders"] if not _is_shared(f)
                or include_shared]
        if len(sibs) < 2:
            continue

        def _count(folder):
            prefix = str(folder.get("path") or "").lstrip("/") + "/"
            return sum(1 for r in files
                       if str(r.get("path") or "").lstrip("/").startswith(prefix))

        canonical = max(sibs, key=_count)
        canon_path = str(canonical.get("path") or "").lstrip("/")
        for other in sibs:
            if other["id"] == canonical["id"]:
                continue
            other_path = str(other.get("path") or "").lstrip("/")
            for r in files:
                path = str(r.get("path") or "").lstrip("/")
                if not path.startswith(other_path + "/"):
                    continue
                if r.get("id") in planned:
                    continue
                rel = path[len(other_path) + 1:]
                dest_parent = f"{canon_path}/{os.path.dirname(rel)}" \
                    if os.path.dirname(rel) else canon_path
                if by_year:
                    day = drive_row_date(r)
                    if day:
                        dest_parent = f"{canon_path}/{day.year}" + \
                            (f"/{os.path.dirname(rel)}" if os.path.dirname(rel) else "")
                actions.append(_row(
                    r, "move_file", r.get("name") or "", dest_parent,
                    f"merge similar folder '{other_path}' into '{canon_path}'"))
                planned[r.get("id")] = True
            actions.append({
                "action": "trash_folder", "account_id": other.get("account_id") or account,
                "file_id": other.get("id") or "", "current_path": other_path,
                "current_name": other.get("name") or "",
                "current_parent_path": os.path.dirname(other_path),
                "desired_name": other.get("name") or "",
                "desired_parent_path": os.path.dirname(other_path),
                "keeper_path": canon_path,
                "reason": "empty after merging files into canonical folder",
            })

    # 3) Folder renames to cleaned names (skip folders being merged away).
    merging_away = {a["file_id"] for a in actions if a["action"] == "trash_folder"}
    for f in analysis["_folders"]:
        if f.get("id") in merging_away:
            continue
        if _is_shared(f) and not include_shared:
            continue
        path = str(f.get("path") or "").lstrip("/")
        if not path.startswith(root + "/") and path != root:
            continue
        clean = _norm_folder_name(f.get("name") or "")
        if clean and clean != (f.get("name") or ""):
            parent = os.path.dirname(path)
            desired = f"{parent}/{clean}" if parent else clean
            actions.append({
                "action": "rename_folder",
                "account_id": f.get("account_id") or account,
                "file_id": f.get("id") or "", "current_path": path,
                "current_name": f.get("name") or "",
                "current_parent_path": parent,
                "desired_name": clean,
                "desired_parent_path": parent,
                "keeper_path": "", "reason": "cleaned folder name",
            })

    # 4) Loose root files -> year subfolders (only with by_year).
    if by_year:
        for r in analysis["_loose"]:
            if id(r) not in file_ids or r.get("id") in planned:
                continue
            dest = _dest_parent({**r, "path": str(r.get("path") or "")})
            if dest != root:
                actions.append(_row(
                    r, "move_file", r.get("name") or "", dest,
                    "group loose file by year"))

    # Manual folder assignments override destinations for matched files.
    if manual_map:
        for a in actions:
            if a["action"] in ("move_file", "rename_folder"):
                src = Path(a["current_path"])
                for src_root, dest_root in sorted(manual_map.items(),
                                                  key=lambda kv: -len(kv[0])):
                    if a["current_path"].startswith(src_root + "/"):
                        a["desired_parent_path"] = dest_root
                        a["reason"] = (a["reason"]
                                       + f"; manual destination for {src_root}")
                        break
    summary = dict(analysis)
    for key in ("_exact_dups", "_clusters", "_empty", "_loose", "_folders", "_files"):
        summary.pop(key, None)
    summary["planned_actions"] = len(actions)
    summary["by_action"] = dict(Counter(a["action"] for a in actions))
    return actions, summary


def write_report_md(actions, summary, account, root, log_path=""):
    lines = [
        f"# Drive Organization Report — {root}",
        f"",
        f"- Account: `{account}`",
        f"- Files under root: {summary.get('file_count', 0)} "
        f"({summary.get('shared_count', 0)} shared-with-you)",
        f"- Folders: {summary.get('folder_count', 0)} · "
        f"Size: {summary.get('total_size', 0)} bytes",
        f"- Exact-duplicate extras: {summary.get('exact_duplicate_files', 0)} "
        f"in {summary.get('exact_duplicate_groups', 0)} group(s)",
        f"- Empty folders: {summary.get('empty_folders', 0)} · "
        f"Similar-name clusters: {summary.get('similar_clusters', 0)} · "
        f"Loose root files: {summary.get('loose_files', 0)}",
        f"- Planned actions: {summary.get('planned_actions', len(actions))} "
        f"{summary.get('by_action', {})}",
    ]
    if log_path:
        lines += ["", f"Undo log: `{log_path}` "
                      f"(reverse renames/moves and untrash from there)"]
    lines += ["", "## Actions"]
    for a in actions:
        lines.append(f"- [{a['action']}] `{a['current_path']}` → "
                     f"`{a['desired_parent_path']}/{a['desired_name']}`"
                     + (f" (keeper: `{a['keeper_path']}`)" if a.get("keeper_path") else "")
                     + f" — {a['reason']}")
    lines += ["", "## Where to find things",
              "`Ringo/<Category>/…` on Drive mirrors the local sorted output; "
              "merged folders keep their files under the canonical folder name."]
    return "\n".join(lines) + "\n"


def execute_simplify_plan(rows, service_factory, workers=4):
    """Apply plan rows (rename/move/trash) in parallel with capability checks."""
    from .apply import _execute_with_retry
    from .ringo_bridge import _ensure_path, _find_path_ids_anywhere

    main_svcs = {}
    folder_cache = {}

    def main_svc(account):
        if account not in main_svcs:
            main_svcs[account] = service_factory(account)
        return main_svcs[account]

    # Resolve/create desired parent folders serially.
    desired_pid = {}
    current_pid = {}
    for r in rows:
        svc0 = main_svc(r["account_id"])
        for key, path, create in (
                ((r["account_id"], r["desired_parent_path"]), r["desired_parent_path"], True),
                ((r["account_id"], r["current_parent_path"]), r["current_parent_path"], False)):
            if key in desired_pid and not create:
                continue
            if key in current_pid and not create:
                continue
            ids = _find_path_ids_anywhere(svc0, path) if path else None
            if ids:
                walked = []
                for seg, fid in zip([s for s in str(path).split("/") if s.strip()], ids):
                    walked.append(seg.strip())
                    folder_cache["/".join(walked)] = fid
                pid = ids[-1]
            elif create and path:
                pid = _ensure_path(svc0, path, folder_cache)
            else:
                pid = None
            if create:
                desired_pid[key] = pid
            else:
                current_pid[key] = pid

    thread_local = threading.local()

    def thread_svc(account):
        svcs = getattr(thread_local, "services", None)
        if svcs is None:
            svcs = thread_local.services = {}
        if account not in svcs:
            svcs[account] = service_factory(account)
        return svcs[account]

    def _caps(svc, file_id):
        resp = _execute_with_retry(lambda: svc.files().get(
            fileId=file_id, fields="capabilities(canEdit,canRename,canDelete)"))
        return (resp or {}).get("capabilities") or {}

    def _job(row):
        svc = thread_svc(row["account_id"])
        action = row["action"]
        caps = _caps(svc, row["file_id"])
        if action == "trash_file" or action == "trash_folder":
            if caps.get("canDelete") is False:
                raise PermissionError(
                    f"no delete permission on {row['current_path']}")
            _execute_with_retry(lambda: svc.files().update(
                fileId=row["file_id"], body={"trashed": True}))
        else:
            if caps.get("canEdit") is False and caps.get("canRename") is False:
                raise PermissionError(
                    f"no edit permission on {row['current_path']} (Viewer share?)")
            new_pid = desired_pid.get((row["account_id"], row["desired_parent_path"]))
            old_pid = current_pid.get((row["account_id"], row["current_parent_path"]))
            extra = {}
            if new_pid and new_pid != old_pid:
                extra["addParents"] = new_pid
                if old_pid:
                    extra["removeParents"] = old_pid
            _execute_with_retry(lambda: svc.files().update(
                fileId=row["file_id"], body={"name": row["desired_name"]}, **extra))
        return {**row, "event": "simplified",
                "ts": datetime.now(timezone.utc).isoformat(),
                "old_parent_id": current_pid.get(
                    (row["account_id"], row["current_parent_path"])),
                "new_parent_id": desired_pid.get(
                    (row["account_id"], row["desired_parent_path"]))}

    from concurrent.futures import ThreadPoolExecutor, as_completed
    renamed = errors = 0
    entries = []
    done = 0
    # File actions first, folder trashes last (folders must be empty by then).
    ordered = [r for r in rows if r["action"] != "trash_folder"] + \
              [r for r in rows if r["action"] == "trash_folder"]
    with ThreadPoolExecutor(max_workers=max(1, int(workers or 1))) as pool:
        futures = [pool.submit(_job, r) for r in ordered]
        for fut in as_completed(futures):
            done += 1
            try:
                entries.append(fut.result())
                renamed += 1
            except Exception as exc:
                errors += 1
                print(f"  FAILED simplify: {str(exc)[:300]}", flush=True)
            print(f"progress {done}/{len(ordered)} simplifying", flush=True)
    return renamed, errors, entries


def _plan_mode(args):
    with open(args.inventory, newline="", encoding="utf-8") as f:
        inv_rows = list(csv.DictReader(f))
    manual = {}
    for item in (getattr(args, "manual_folder", None) or []):
        if "=" in item:
            src, dest = item.split("=", 1)
            manual[src.strip()] = dest.strip()
    actions, summary = build_simplify_plan(
        inv_rows, args.account, args.root, include_shared=bool(args.include_shared),
        by_year=bool(args.by_year), manual_map=manual)
    os.makedirs(args.output_dir, exist_ok=True)
    stamp = date.today().isoformat()
    csv_path = os.path.join(args.output_dir, f"drive_simplify_plan_{stamp}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(actions)
    md_path = os.path.join(args.output_dir, f"drive_organize_{stamp}.md")
    Path(md_path).write_text(
        write_report_md(actions, summary, args.account, args.root),
        encoding="utf-8")
    print(f"Analysis: {summary['file_count']} files, "
          f"{summary['exact_duplicate_files']} exact-duplicate extras, "
          f"{summary['empty_folders']} empty folders, "
          f"{summary['similar_clusters']} similar clusters, "
          f"{summary['loose_files']} loose")
    print(f"Planned actions: {summary['planned_actions']} {summary['by_action']}")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


def _execute_mode(args):
    if not (args.execute and args.confirm):
        print("Refusing to execute: pass BOTH --execute and --confirm.")
        return 2
    if not args.plan or not os.path.exists(args.plan):
        print("No simplify plan CSV found. Run plan first.")
        return 2
    with open(args.plan, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    from .auth import FULL_SCOPE, get_service_for_account

    def factory(account):
        return get_service_for_account(account, scopes=[FULL_SCOPE],
                                       config_path=args.config)

    renamed, errors, entries = execute_simplify_plan(rows, factory,
                                                     workers=args.workers)
    os.makedirs(args.log_dir, exist_ok=True)
    log_path = os.path.join(
        args.log_dir, f"drive_simplify_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
    with open(log_path, "w", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")
    # Post-execute report (local + optional copy into the Drive folder).
    summary = {"file_count": "", "shared_count": "", "folder_count": "",
               "total_size": "", "exact_duplicate_files": "",
               "exact_duplicate_groups": "", "empty_folders": "",
               "similar_clusters": "", "loose_files": "",
               "planned_actions": len(rows),
               "by_action": dict(Counter(r["action"] for r in rows))}
    root = rows[0]["current_parent_path"] if rows else ""
    report_text = write_report_md(rows, summary,
                                  rows[0]["account_id"] if rows else "",
                                  "", log_path=log_path)
    report_path = os.path.join(args.log_dir,
                               f"drive_organize_{date.today().isoformat()}.md")
    Path(report_path).write_text(report_text, encoding="utf-8")
    print(f"SIMPLIFY_TOTAL renamed={renamed} errors={errors}")
    print(f"Log: {log_path}\nReport: {report_path}")
    if getattr(args, "upload_report", False) and rows:
        try:
            from googleapiclient.http import MediaFileUpload
            from .ringo_bridge import _find_path_anywhere

            acct = rows[0]["account_id"]
            svc = factory(acct)
            root_path = os.path.dirname(rows[0]["current_path"]) or ""
            # Report goes to the common root (parent of the top action's folder).
            top = root_path.split("/")[0] if root_path else ""
            pid = _find_path_anywhere(svc, top) if top else None
            if pid:
                media = MediaFileUpload(report_path, mimetype="text/markdown")
                svc.files().create(
                    body={"name": os.path.basename(report_path), "parents": [pid]},
                    media_body=media, fields="id").execute()
                print(f"Report uploaded to Drive folder {top}/")
        except Exception as exc:
            print(f"  report upload failed (local copy kept): {exc}", flush=True)
    return 0 if errors == 0 else 1


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Analyze + simplify a Drive folder (shared-safe, preview first)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="Analyze + write simplify plan/report (dry-run)")
    p.add_argument("--inventory", required=True)
    p.add_argument("--account", required=True)
    p.add_argument("--root", required=True)
    p.add_argument("--include-shared", action="store_true")
    p.add_argument("--by-year", action="store_true")
    p.add_argument("--manual-folder", action="append",
                   help="'Source/Path=Destination/Path' (repeatable)")
    p.add_argument("--output-dir", default="reports")
    e = sub.add_parser("execute", help="Execute a simplify plan")
    e.add_argument("--plan", required=True)
    e.add_argument("--config", default="config.yaml")
    e.add_argument("--log-dir", default="logs")
    e.add_argument("--workers", type=int, default=4)
    e.add_argument("--upload-report", action="store_true",
                   help="Also upload the MD report into the Drive folder root")
    e.add_argument("--execute", action="store_true")
    e.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)
    return _plan_mode(args) if args.cmd == "plan" else _execute_mode(args)


if __name__ == "__main__":
    raise SystemExit(main())
