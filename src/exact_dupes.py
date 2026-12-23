"""Exact-duplicates cleanup plan (dry-run, offline from inventory cache).

Groups owned files by md5Checksum+size; proposes trashing every copy
except the oldest (keeper). Execute via src.apply (file trash support),
with undo log. Google-native files have no md5 and are never included.
"""
import argparse
import csv
import glob
import json
import os
from datetime import date

from .duplicates import find_exact_duplicates
from .inventory import _human_size


def build_exact_dupe_plan(enriched):
    owned = [r for r in enriched if r.get("is_owned", True) and r["category"] != "Folder"]
    path_by_id = {r["id"]: r.get("path", r.get("name", "")) for r in enriched}
    groups = find_exact_duplicates(owned)
    rows = []
    for gi, g in enumerate(groups, 1):
        keeper_path = path_by_id.get(g["keeper_id"], g["keeper_name"])
        for m in g["files"]:
            if m["is_keeper"]:
                continue
            rows.append(
                {
                    "action": "trash_proposed",
                    "target_type": "file",
                    "file_id": m["id"],
                    "file_name": m["name"],
                    "current_path": path_by_id.get(m["id"], m["name"]),
                    "file_count": 1,
                    "size_bytes": m["size"],
                    "keeper_file_id": g["keeper_id"],
                    "keeper_path": keeper_path,
                    "group": gi,
                    "reason": f"exact duplicate (same md5+size) of keeper {keeper_path}",
                }
            )
    rows.sort(key=lambda r: (r["group"], r["current_path"]))
    return rows, groups


def write_plan(rows, groups, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"exact_duplicates_plan_{when}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["action", "target_type", "file_id", "file_name", "current_path",
                        "file_count", "size_bytes", "keeper_file_id", "keeper_path", "group", "reason"],
        )
        writer.writeheader()
        writer.writerows(rows)

    wasted = sum(r["size_bytes"] for r in rows)
    lines = [
        f"# Exact Duplicates Plan (dry-run) - {when}",
        "",
        "> DRY RUN ONLY. Nothing trashed. Owned files only; oldest copy kept.",
        "",
        f"- Duplicate groups: {len(groups)}",
        f"- Files proposed for Trash: **{len(rows)}** ({_human_size(wasted)} reclaimable)",
        "",
        "## How to approve / veto",
        "",
        "1. Open the CSV. Each row is a non-keeper copy; keeper_path is kept.",
        "2. Delete rows to keep those copies.",
        "3. Execute:",
        f"   `python3 -m src.apply --plan reports/exact_duplicates_plan_{when}.csv --execute --confirm`",
        "4. Undo: `python -m src.undo --log <apply log> --execute --confirm` (Trash, 30 days).",
        "",
        "Full row list is in the CSV.",
        "",
    ]
    md_path = os.path.join(output_dir, f"exact_duplicates_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return csv_path, md_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Exact duplicates plan (dry-run, offline)")
    parser.add_argument("--input-json", help="Inventory cache (default: latest in reports/)")
    parser.add_argument("--output-dir", default="reports")
    args = parser.parse_args(argv)

    print("Exact duplicates plan (dry-run, offline)\n")
    input_path = args.input_json
    if not input_path:
        candidates = sorted(glob.glob(os.path.join(args.output_dir, "inventory_*.json")))
        input_path = candidates[-1] if candidates else None
    if not input_path or not os.path.exists(input_path):
        print("No inventory cache found. Run `python -m src.inventory` first.")
        return 2
    with open(input_path, encoding="utf-8") as f:
        data = json.load(f)
    enriched = data["files"] if isinstance(data, dict) else data
    rows, groups = build_exact_dupe_plan(enriched)
    csv_path, md_path = write_plan(rows, groups, args.output_dir)
    print(f"Groups: {len(groups)}  Files to trash: {len(rows)} "
          f"({_human_size(sum(r['size_bytes'] for r in rows))})")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
