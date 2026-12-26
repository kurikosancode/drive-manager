"""Phase 1: READ-ONLY Drive inventory/audit. Makes no writes to Drive.

Usage:
    python -m src.inventory                     # live audit via API
    python -m src.inventory --input-json FILE   # re-report from a cache (offline/tests)
    python -m src.inventory --limit 100         # quick smoke test, first 100 entries

Outputs (reports/inventory_<date>.*):
    .md   human summary (totals, root-loose breakdown, folder merges, duplicates)
    .csv  every file with path + category
    duplicates_<date>.csv, folder_merges_<date>.csv
    inventory_<date>.json  enriched cache consumed by later phases
"""
import argparse
import csv
import json
import os
import sys
import time
from collections import Counter
from datetime import date

from .auth import READONLY_SCOPE, MissingCredentialsError, get_service
from .classify import FALLBACK, FOLDER_MIME, classify_file, load_rules
from .duplicates import find_exact_duplicates, find_probable_duplicates
from .folders import compute_folder_stats, find_merge_candidates, group_candidates

_FIELDS = (
    "nextPageToken, files(id,name,mimeType,size,md5Checksum,createdTime,"
    "modifiedTime,parents,shared,driveId,thumbnailLink,"
    "imageMediaMetadata(width,height),videoMediaMetadata(width,height,durationMillis),"
    "owners(emailAddress,displayName))"
)


def _size(f):
    try:
        return int(f.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def _is_root_loose(f, by_id=None):
    """True if the file sits directly in My Drive root.

    List responses omit parents for shared-with-me items, return the
    literal 'root' for some, and the REAL root folder id for owned root
    files - that real id is never itself in the fetched file list, so a
    single parent missing from by_id also means root-level.
    """
    parents = f.get("parents") or []
    if not parents or parents == ["root"]:
        return True
    if by_id is not None and len(parents) == 1 and parents[0] not in by_id:
        return True
    return False


def _list_page(service, page_size, page_token, retries=5):
    last_exc = None
    for attempt in range(retries):
        try:
            return (
                service.files()
                .list(
                    q="trashed = false",
                    spaces="drive",
                    corpora="user",
                    supportsAllDrives=False,
                    includeItemsFromAllDrives=False,
                    pageSize=page_size,
                    pageToken=page_token,
                    fields=_FIELDS,
                    orderBy="folder,name",
                )
                .execute()
            )
        except Exception as exc:
            last_exc = exc
            status = getattr(exc, "status_code", None) or getattr(
                getattr(exc, "resp", None), "status", None
            )
            transient = isinstance(exc, (ConnectionError, TimeoutError))
            if (status not in (403, 429, 500, 503) and not transient) \
                    or attempt == retries - 1:
                raise
            wait = 2**attempt * 2
            print(f"  API error {status}, retrying in {wait}s...", flush=True)
            time.sleep(wait)
    raise last_exc


def fetch_all_files(service, page_size=1000, limit=None):
    """Paginate files.list over My Drive only, with backoff on quota errors."""
    all_files = []
    page_token = None
    while True:
        resp = _list_page(service, page_size, page_token)
        all_files.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        print(f"  ...{len(all_files)} entries fetched", flush=True)
        if not page_token or (limit is not None and len(all_files) >= limit):
            break
    return all_files[:limit] if limit else all_files


def build_paths(files):
    """id -> path like 'Photos/2025/img.jpg' (root items have no prefix)."""
    by_id = {f["id"]: f for f in files if f.get("id")}
    memo = {}

    def path_of(fid, seen=frozenset()):
        if fid in memo:
            return memo[fid]
        f = by_id.get(fid)
        if f is None or fid in seen:
            return ""
        parents = f.get("parents") or []
        parent_id = parents[0] if parents else "root"
        name = f.get("name") or "(unnamed)"
        if parent_id in ("root", None) or parent_id not in by_id:
            result = name
        else:
            parent_path = path_of(parent_id, seen | {fid})
            result = f"{parent_path}/{name}" if parent_path else name
        memo[fid] = result
        return result

    return {fid: path_of(fid) for fid in by_id}


def _owner_email(f):
    owners = f.get("owners") or []
    if owners:
        return owners[0].get("emailAddress") or ""
    return ""


def infer_user_email(files):
    """Dominant owner by total size - fallback for offline/cached runs."""
    sizes = Counter()
    for f in files:
        email = _owner_email(f)
        if email:
            sizes[email] += _size(f)
    return sizes.most_common(1)[0][0] if sizes else None


def fetch_about(service):
    """Current user + real quota usage. Returns (email, quota_dict)."""
    try:
        about = (
            service.about()
            .get(fields="user(emailAddress),storageQuota(limit,usage,usageInDrive,usageInDriveTrash)")
            .execute()
        )
    except Exception:
        return None, None
    email = (about.get("user") or {}).get("emailAddress")
    return email, about.get("storageQuota")


def analyze(files, categories, current_user_email=None, quota=None, account_id=None):
    """Pure analysis over a file list — used by live runs and tests alike.

    Shared-with-you files (owned by others) are flagged is_owned=False:
    excluded from headline owned totals and from all future plans.
    Rows are stamped with account_id (explicit arg, else any account_id
    already on the cached files, else "main").
    """
    user_email = current_user_email
    email_inferred = False
    if not user_email:
        user_email = infer_user_email(files)
        email_inferred = True
    paths = build_paths(files)
    by_id = {f["id"]: f for f in files if f.get("id")}
    category_by_id = {}
    enriched = []
    for f in files:
        cat = classify_file(f, categories)
        category_by_id[f.get("id")] = cat
        path = paths.get(f.get("id"), f.get("name") or "")
        row = dict(f)
        # Flatten thumbnail/media metadata for CSV consumers (visual
        # duplicate scans need thumbnailLink + dimensions per file).
        _img = f.get("imageMediaMetadata") or {}
        _vid = f.get("videoMediaMetadata") or {}
        row["thumbnailLink"] = f.get("thumbnailLink") or ""
        row["width"] = _img.get("width") or _vid.get("width") or ""
        row["height"] = _img.get("height") or _vid.get("height") or ""
        row["durationMillis"] = _vid.get("durationMillis") or ""
        row["size_int"] = _size(f)
        row["category"] = cat
        row["path"] = path
        row["top_level"] = path.split("/")[0] if "/" in path else "(root)"
        row["is_root_loose"] = _is_root_loose(f, by_id) and cat != "Folder"
        owner = _owner_email(f)
        row["owner_email"] = owner
        row["is_owned"] = (owner == user_email) if (user_email and owner) else True
        row["account_id"] = account_id or f.get("account_id") or "main"
        enriched.append(row)

    plain_files = [r for r in enriched if r["category"] != "Folder"]
    folders = [r for r in enriched if r["category"] == "Folder"]
    by_category = Counter(r["category"] for r in plain_files)
    by_category_size = Counter()
    for r in plain_files:
        by_category_size[r["category"]] += r["size_int"]

    root_loose = [r for r in plain_files if r["is_root_loose"]]
    root_by_category = Counter(r["category"] for r in root_loose)

    folder_stats = compute_folder_stats(enriched, category_by_id, paths)
    merge_pairs = find_merge_candidates(folder_stats)
    merge_groups = group_candidates(merge_pairs)
    empty_folders = [s for s in folder_stats if s["empty"]]

    exact_dups = find_exact_duplicates(enriched)
    probable_dups = find_probable_duplicates(enriched, exact_dups)

    owned_files_list = [r for r in plain_files if r.get("is_owned")]
    return {
        "enriched_files": enriched,
        "total_files": len(plain_files),
        "total_folders": len(folders),
        "total_size": sum(r["size_int"] for r in plain_files),
        "current_user_email": user_email,
        "user_email_inferred": email_inferred,
        "account_id": account_id
        or next((f.get("account_id") for f in files if f.get("account_id")), "main"),
        "quota": quota,
        "owned_files": len(owned_files_list),
        "owned_size": sum(r["size_int"] for r in owned_files_list),
        "other_owned_files": len(plain_files) - len(owned_files_list),
        "other_owned_size": sum(r["size_int"] for r in plain_files) - sum(r["size_int"] for r in owned_files_list),
        "by_category": dict(by_category),
        "by_category_size": dict(by_category_size),
        "root_loose_count": len(root_loose),
        "root_loose_owned_count": sum(1 for r in root_loose if r.get("is_owned", True)),
        "root_by_category": dict(root_by_category),
        "shared_count": sum(1 for r in plain_files if r.get("shared")),
        "google_native_count": sum(
            1
            for r in plain_files
            if (r.get("mimeType") or "").startswith("application/vnd.google-apps.")
        ),
        "folder_stats": folder_stats,
        "empty_folders": empty_folders,
        "merge_pairs": merge_pairs,
        "merge_groups": merge_groups,
        "exact_duplicates": exact_dups,
        "probable_duplicates": probable_dups,
    }


def _human_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} PB"


def _write_csv(path, fieldnames, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def render_markdown(a, when):
    top_folders = sorted(a["folder_stats"], key=lambda s: s["file_count"], reverse=True)[:20]
    lines = [
        f"# Drive Inventory - {when}",
        "",
        "> READ-ONLY audit. Nothing was moved, renamed, or deleted.",
        "",
        "## Totals",
        "",
        f"- Files owned by you: **{a.get('owned_files', a['total_files'])}** ({_human_size(a.get('owned_size', a['total_size']))}) - what counts/plans use",
        f"- Files shared with you (other owners, excluded from plans): {a.get('other_owned_files', 0)} ({_human_size(a.get('other_owned_size', 0))})",
        f"- All listed files: {a['total_files']} ({_human_size(a['total_size'])}) (context only)",
        f"- Folders: {a['total_folders']} (empty: {len(a['empty_folders'])})",
        f"- Loose owned files in root: **{a.get('root_loose_owned_count', a['root_loose_count'])}** (movable; plus {a['root_loose_count'] - a.get('root_loose_owned_count', a['root_loose_count'])} shared-with-me items, ignored)",
        f"- Shared-flagged items: {a['shared_count']} (includes files you own but shared out)",
        f"- Google-native files (Docs/Sheets/Slides): {a['google_native_count']}",
        "",
        "## Files by type/category",
        "",
        "| Category | Files | Size |",
        "|---|---|---|",
    ]
    for cat, count in sorted(a["by_category"].items()):
        lines.append(f"| {cat} | {count} | {_human_size(a['by_category_size'].get(cat, 0))} |")
    quota = a.get("quota") or {}
    if quota:
        def _gb(v):
            try:
                return _human_size(int(v))
            except Exception:
                return "?"

        lines += [
            "",
            "## Google storage quota (from Drive)",
            "",
            f"- Used: {_gb(quota.get('usage'))} of {_gb(quota.get('limit'))} "
            f"(in Drive: {_gb(quota.get('usageInDrive'))}, in Trash: {_gb(quota.get('usageInDriveTrash'))})",
        ]
    lines += ["", "## Loose root files by category (what v1 would sort)", ""]
    if a["root_by_category"]:
        for cat, count in sorted(a["root_by_category"].items()):
            lines.append(f"- {cat}: {count}")
    else:
        lines.append("- none")

    lines += ["", "## Largest folders (recursive)", "", "| Folder | Files | Size | Dominant type |", "|---|---|---|---|"]
    for s in top_folders:
        lines.append(
            f"| {s['path']} | {s['file_count']} | {_human_size(s['size_bytes'])} | {s['dominant_category'] or '-'} |"
        )

    lines += ["", "## Empty folders", ""]
    if a["empty_folders"]:
        for s in a["empty_folders"]:
            lines.append(f"- `{s['path']}`")
    else:
        lines.append("- none")

    lines += ["", "## Possible folder merges (review - nothing merged yet)", ""]
    if a["merge_groups"]:
        for i, group in enumerate(a["merge_groups"], 1):
            # avoid double-counting: skip members nested inside another member
            total = sum(
                g["files"]
                for g in group
                if not any(
                    other is not g and g["path"].startswith(other["path"] + "/")
                    for other in group
                )
            )
            lines.append(f"### Group {i}: could become one folder ({total} files total)")
            lines.append("")
            for g in group:
                lines.append(f"- `{g['path']}` - {g['files']} files")
            lines.append("")
        lines.append("Pair details with scores/reasons are in the folder_merges CSV.")
    elif a["merge_pairs"]:
        for p in a["merge_pairs"]:
            lines.append(
                f"- `{p['path_a']}` ↔ `{p['path_b']}` (score {p['combined_score']}): {'; '.join(p['reasons'])}"
            )
    else:
        lines.append("- No similar-folder pairs found above threshold.")

    lines += ["", "## Duplicates (reported only - nothing deleted)", ""]
    wasted_exact = sum(g["wasted_bytes"] for g in a["exact_duplicates"])
    lines.append(f"- Exact-duplicate groups (same checksum+size): **{len(a['exact_duplicates'])}**, "
                 f"wasted space if removed: {_human_size(wasted_exact)}")
    lines.append(f"- Probable groups (same name+size, Google-native, verify manually): "
                 f"{len(a['probable_duplicates'])}")
    lines.append("")
    lines.append("Full lists: duplicates CSV.")
    lines += [
        "",
        "## Suggested next steps",
        "",
        "1. Confirm the merge groups above (keep / merge / ignore each).",
        "2. Tune `rules.yaml` categories if any bucket looks wrong.",
        "3. Approve dry-run plan generation (Phase 2) - still no writes to Drive.",
        "",
    ]
    return "\n".join(lines)


def write_reports(analysis, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)

    inv_csv = os.path.join(output_dir, f"inventory_{when}.csv")
    _write_csv(
        inv_csv,
        ["id", "name", "path", "top_level", "category", "mimeType", "size_int",
         "md5Checksum", "createdTime", "modifiedTime", "is_root_loose", "shared", "parents",
         "owner_email", "is_owned", "account_id", "thumbnailLink", "width", "height",
         "durationMillis"],
        analysis["enriched_files"],
    )

    dup_rows = []
    for i, g in enumerate(analysis["exact_duplicates"] + analysis["probable_duplicates"], 1):
        for m in g["files"]:
            dup_rows.append(
                {"group": i, "kind": g["kind"], **m, "keeper_name": g["keeper_name"]}
            )
    _write_csv(
        os.path.join(output_dir, f"duplicates_{when}.csv"),
        ["group", "kind", "id", "name", "size", "createdTime", "is_keeper", "proposed_name", "keeper_name"],
        dup_rows,
    )

    merge_rows = [
        {**p, "reasons": "; ".join(p["reasons"])} for p in analysis["merge_pairs"]
    ]
    _write_csv(
        os.path.join(output_dir, f"folder_merges_{when}.csv"),
        ["folder_a", "path_a", "files_a", "folder_b", "path_b", "files_b",
         "name_score", "content_score", "combined_score", "same_parent", "nested", "reasons"],
        merge_rows,
    )

    with open(os.path.join(output_dir, f"inventory_{when}.json"), "w", encoding="utf-8") as f:
        json.dump(analysis["enriched_files"], f, ensure_ascii=False, indent=1)

    md_path = os.path.join(output_dir, f"inventory_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(render_markdown(analysis, when))

    return md_path


def _load_config(path):
    cfg = {"credentials_path": "credentials.json", "token_path": "token.json",
           "accounts_path": "accounts.yaml",
           "rules_path": "rules.yaml", "output_dir": "reports", "page_size": 1000,
           "exclude_folder_names": []}
    if path and os.path.exists(path):
        import yaml

        with open(path, encoding="utf-8") as f:
            loaded = yaml.safe_load(f) or {}
        cfg.update(loaded)
    return cfg


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only Google Drive inventory (Phase 1)")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--input-json", help="Offline mode: re-report from a cached inventory JSON")
    parser.add_argument("--limit", type=int, help="Only fetch the first N entries (smoke test)")
    parser.add_argument("--output-dir", help="Override output directory")
    parser.add_argument("--account", help="Account from accounts.yaml (default: main; "
                    "explicit account writes to <output_dir>/<account>/)")
    parser.add_argument("--accounts", help="Account registry path (default: config accounts_path)")
    args = parser.parse_args(argv)

    cfg = _load_config(args.config)
    account_name = args.account or "main"
    if args.account or os.path.exists(args.accounts or cfg.get("accounts_path") or ""):
        from .accounts import UnknownAccountError, get_account, load_registry

        try:
            entry = get_account(
                account_name,
                load_registry(
                    accounts_path=args.accounts or cfg.get("accounts_path") or "accounts.yaml",
                    config_path=args.config,
                ),
            )
        except UnknownAccountError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        cfg["credentials_path"] = entry["credentials_path"]
        cfg["token_path"] = entry["token_path"]
    if args.output_dir:
        output_dir = args.output_dir
    elif args.account:
        output_dir = os.path.join(cfg["output_dir"], account_name)
    else:
        output_dir = cfg["output_dir"]
    categories = load_rules(cfg["rules_path"])

    print(f"Phase 1 - READ-ONLY audit (account: {account_name}). No writes will be made to Drive.\n")

    current_user_email = None
    quota = None
    if args.input_json:
        print(f"Loading cached inventory from {args.input_json} ...")
        with open(args.input_json, encoding="utf-8") as f:
            data = json.load(f)
        files = data["files"] if isinstance(data, dict) else data
    else:
        try:
            service = get_service(
                scopes=[READONLY_SCOPE],
                credentials_path=cfg["credentials_path"],
                token_path=cfg["token_path"],
            )
        except MissingCredentialsError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        current_user_email, quota = fetch_about(service)
        print("Fetching file list from Drive (My Drive only)...")
        files = fetch_all_files(service, page_size=int(cfg["page_size"]), limit=args.limit)
        print(f"Fetched {len(files)} entries.\n")

    exclude = {str(x).lower() for x in (cfg.get("exclude_folder_names") or [])}
    if exclude:
        files = [f for f in files if (f.get("name") or "").lower() not in exclude]

    analysis = analyze(files, categories, current_user_email=current_user_email,
                       quota=quota, account_id=account_name)
    md_path = write_reports(analysis, output_dir)

    print(f"Files owned by you: {analysis['owned_files']}  "
          f"(shared-with-you excluded: {analysis['other_owned_files']})  "
          f"Folders: {analysis['total_folders']}  Loose in root: {analysis['root_loose_count']}")
    print(f"Exact-duplicate groups: {len(analysis['exact_duplicates'])}  "
          f"Merge-candidate groups: {len(analysis['merge_groups'])}")
    print(f"\nReport written to: {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
