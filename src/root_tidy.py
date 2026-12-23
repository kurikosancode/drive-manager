"""Root tidy plan (dry-run, offline from inventory cache).

1. Tucks the 9 loose-file TYPE folders under one Files_by_Type/ parent,
   so root reads as topics + one type container.
2. Distributes Unsorted_Review's folders into real topics.
3. Trashes the then-empty Unsorted_Review folder (executed last).

Assignments for the unsorted folders were made by inspecting their
contents in the audit (filenames/categories), documented per-row.
Execute via src.apply (folder moves + trash, undo log).
"""
import argparse
import csv
import glob
import json
import os
from datetime import date

from .classify import load_rules
from .inventory import analyze, _human_size

TYPE_FOLDERS = [
    "01_Photos_Images", "02_Videos", "03_Audio_Music", "04_Documents_PDFs",
    "05_Spreadsheets", "08_Code_Data", "09_Installers", "Google_Docs", "Google_Sheets",
]
TYPE_PARENT = "Files_by_Type"

# Folder name -> topic, from inspecting contents:
# Others/Heh = personal screenshots & photos; Random = letters to friends;
# FPL Flyer = printable flyer PDFs; Top = Top-Students-Print.pdf
UNSORTED_ASSIGNMENTS = {
    "Others": "Personal",
    "Heh": "Personal",
    "Random": "Personal",
    "FPL Flyer": "School",
    "Top": "School",
}
UNSORTED_PARENT = "Unsorted_Review"


def build_root_tidy_plan(enriched, folder_stats):
    stats_by_id = {s["folder_id"]: s for s in folder_stats}
    rows = []
    unsorted_row = None
    unsorted_id = next(
        (r["id"] for r in enriched
         if r["category"] == "Folder" and (r.get("path") or "") == UNSORTED_PARENT),
        "",
    )
    for r in enriched:
        if r["category"] != "Folder" or not r.get("is_owned", True):
            continue
        path = r.get("path") or ""
        stats = stats_by_id.get(r["id"], {"file_count": 0, "size_bytes": 0})
        if "/" not in path and path in TYPE_FOLDERS:
            rows.append({
                "action": "move_proposed", "target_type": "folder", "folder_id": r["id"],
                "file_name": r["name"], "folder_path": path, "target_folder": TYPE_PARENT,
                "file_count": stats["file_count"], "size_bytes": stats["size_bytes"],
                "reason": "type folder - tuck under Files_by_Type/",
            })
        elif path.startswith(UNSORTED_PARENT + "/") and r["name"] in UNSORTED_ASSIGNMENTS:
            rows.append({
                "action": "move_proposed", "target_type": "folder", "folder_id": r["id"],
                "file_name": r["name"], "folder_path": path,
                "target_folder": UNSORTED_ASSIGNMENTS[r["name"]],
                "expected_parent_id": unsorted_id,
                "file_count": stats["file_count"], "size_bytes": stats["size_bytes"],
                "reason": f"assigned by contents -> {UNSORTED_ASSIGNMENTS[r['name']]}",
            })
        elif path == UNSORTED_PARENT:
            unsorted_row = {
                "action": "trash_proposed", "target_type": "folder", "folder_id": r["id"],
                "file_name": r["name"], "folder_path": path, "target_folder": "",
                "file_count": stats["file_count"], "size_bytes": stats["size_bytes"],
                "reason": "emptied by this plan - trash last",
            }
    if unsorted_row is not None:
        rows.append(unsorted_row)  # must execute last (after children move out)
    return rows


def write_plan(rows, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"root_tidy_plan_{when}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["action", "target_type", "folder_id", "file_name", "folder_path",
                        "target_folder", "expected_parent_id", "file_count", "size_bytes", "reason"],
        )
        writer.writeheader()
        writer.writerows(rows)
    md_path = os.path.join(output_dir, f"root_tidy_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# Root Tidy Plan (dry-run) - {when}\n\n")
        f.write(f"- Moves: {sum(1 for r in rows if r['action'] == 'move_proposed')}\n")
        f.write(f"- Trash: {sum(1 for r in rows if r['action'] == 'trash_proposed')}\n\n")
        for r in rows:
            f.write(f"- [{r['action']}] `{r['folder_path']}` -> `{r['target_folder'] or '-'}` "
                    f"({r['file_count']} files; {r['reason']})\n")
        f.write(f"\nExecute: `python3 -m src.apply --plan reports/root_tidy_plan_{when}.csv --execute --confirm`\n")
    return csv_path, md_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Root tidy plan (dry-run, offline)")
    parser.add_argument("--input-json", help="Inventory cache (default: latest in reports/)")
    parser.add_argument("--output-dir", default="reports")
    args = parser.parse_args(argv)

    print("Root tidy plan (dry-run, offline)\n")
    input_path = args.input_json
    if not input_path:
        candidates = sorted(glob.glob(os.path.join(args.output_dir, "inventory_*.json")))
        input_path = candidates[-1] if candidates else None
    if not input_path or not os.path.exists(input_path):
        print("No inventory cache found. Run `python -m src.inventory` first.")
        return 2
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(input_path, encoding="utf-8") as f:
        data = json.load(f)
    files = data["files"] if isinstance(data, dict) else data
    analysis = analyze(files, load_rules(os.path.join(root, "rules.yaml")))
    rows = build_root_tidy_plan(analysis["enriched_files"], analysis["folder_stats"])
    csv_path, md_path = write_plan(rows, args.output_dir)
    print(f"Moves: {sum(1 for r in rows if r['action'] == 'move_proposed')}  "
          f"Trash: {sum(1 for r in rows if r['action'] == 'trash_proposed')}")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
