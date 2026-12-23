"""Loose-root organizing plan (dry-run, offline from inventory cache).

Proposes moving each owned loose file in My Drive root into a type folder
named by its classification category (e.g. 01_Photos_Images, Google_Docs).
Execute via src.apply (move support, undo log reverses moves to root).
"""
import argparse
import csv
import glob
import json
import os
from collections import Counter
from datetime import date

from .inventory import _human_size


def build_loose_root_plan(enriched):
    rows = []
    for r in enriched:
        if not r.get("is_root_loose") or not r.get("is_owned", True):
            continue
        rows.append(
            {
                "action": "move_proposed",
                "target_type": "file",
                "file_id": r["id"],
                "file_name": r["name"],
                "current_path": r["path"],
                "category": r["category"],
                "target_folder": r["category"],
                "size_bytes": r.get("size_int", 0),
                "file_count": 1,
                "reason": f"type category {r['category']}",
            }
        )
    rows.sort(key=lambda x: (x["target_folder"], x["file_name"].lower()))
    return rows


def write_plan(rows, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"loose_root_plan_{when}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["action", "target_type", "file_id", "file_name", "current_path",
                        "category", "target_folder", "size_bytes", "file_count", "reason"],
        )
        writer.writeheader()
        writer.writerows(rows)

    by_cat = Counter(r["target_folder"] for r in rows)
    lines = [
        f"# Loose Root Plan (dry-run) - {when}",
        "",
        "> DRY RUN ONLY. Nothing moved. Owned loose root files only.",
        "",
        f"- Files to move: **{len(rows)}** ({_human_size(sum(r['size_bytes'] for r in rows))})",
        "",
        "## By target folder",
        "",
    ]
    for cat, n in sorted(by_cat.items()):
        size = sum(r["size_bytes"] for r in rows if r["target_folder"] == cat)
        lines.append(f"- `{cat}/`: {n} files, {_human_size(size)}")
    lines += [
        "",
        "## How to approve / veto",
        "",
        "1. Open the CSV; delete rows (or set action=skip) to keep a file at root.",
        "2. Execute (creates type folders at root if missing, moves files, logs undo):",
        f"   `python3 -m src.apply --plan reports/loose_root_plan_{when}.csv --execute --confirm`",
        "3. Undo moves back to root: `python -m src.undo --log <apply log> --execute --confirm`",
        "",
        "Full row list is in the CSV.",
        "",
    ]
    md_path = os.path.join(output_dir, f"loose_root_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return csv_path, md_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Loose root type-sort plan (dry-run, offline)")
    parser.add_argument("--input-json", help="Inventory cache (default: latest in reports/)")
    parser.add_argument("--output-dir", default="reports")
    args = parser.parse_args(argv)

    print("Loose root plan (dry-run, offline)\n")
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
    rows = build_loose_root_plan(enriched)
    csv_path, md_path = write_plan(rows, args.output_dir)
    print(f"Files to move: {len(rows)} ({_human_size(sum(r['size_bytes'] for r in rows))})")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
