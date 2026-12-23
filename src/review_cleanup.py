"""Review-folder cleanup plan (dry-run, offline from inventory cache).

The 10 folders left at root after topic organizing:
- Empty husks (0 files): proposed Trash (nothing to lose, still undoable)
- Unmatched (Others/Heh/Random/FPL Flyer/Top): proposed move into a single
  Unsorted_Review folder so the root stays clean.
Execute via src.apply (trash + folder-move support, undo log).
"""
import argparse
import csv
import glob
import json
import os
from datetime import date

from .classify import load_rules
from .inventory import analyze

EMPTY_TRASH_NAMES = {"Anime Opening", "Audio test", "jeolee", "Ringo_Maniaz", "MMW Print"}
GROUP_MOVE_NAMES = {"Others", "Heh", "Random", "FPL Flyer", "Top"}
GROUP_TARGET = "Unsorted_Review"


def build_review_cleanup_plan(enriched, folder_stats):
    stats_by_id = {s["folder_id"]: s for s in folder_stats}
    rows = []
    for r in enriched:
        if r["category"] != "Folder" or not r.get("is_owned", True):
            continue
        path = r.get("path") or ""
        if "/" in path:
            continue
        name = r["name"]
        stats = stats_by_id.get(r["id"], {"file_count": 0, "size_bytes": 0})
        if name in EMPTY_TRASH_NAMES:
            if stats["file_count"] == 0:
                rows.append({
                    "action": "trash_proposed", "target_type": "folder", "folder_id": r["id"],
                    "file_name": name, "folder_path": path, "target_folder": "",
                    "file_count": 0, "size_bytes": 0,
                    "reason": "empty folder left at root after topic organizing",
                })
            else:
                rows.append({
                    "action": "review", "target_type": "folder", "folder_id": r["id"],
                    "file_name": name, "folder_path": path, "target_folder": "",
                    "file_count": stats["file_count"], "size_bytes": stats["size_bytes"],
                    "reason": "expected empty but contains files - review manually",
                })
        elif name in GROUP_MOVE_NAMES:
            rows.append({
                "action": "move_proposed", "target_type": "folder", "folder_id": r["id"],
                "file_name": name, "folder_path": path, "target_folder": GROUP_TARGET,
                "file_count": stats["file_count"], "size_bytes": stats["size_bytes"],
                "reason": "unmatched by topic rules - group into Unsorted_Review",
            })
    rows.sort(key=lambda x: (x["action"] != "trash_proposed", x["folder_path"]))
    return rows


def write_plan(rows, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"review_cleanup_plan_{when}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["action", "target_type", "folder_id", "file_name", "folder_path",
                        "target_folder", "file_count", "size_bytes", "reason"],
        )
        writer.writeheader()
        writer.writerows(rows)
    md_path = os.path.join(output_dir, f"review_cleanup_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# Review Cleanup Plan (dry-run) - {when}\n\n")
        f.write(f"- Trash (empty): {sum(1 for r in rows if r['action'] == 'trash_proposed')}\n")
        f.write(f"- Move to {GROUP_TARGET}/: {sum(1 for r in rows if r['action'] == 'move_proposed')}\n")
        f.write(f"- Review: {sum(1 for r in rows if r['action'] == 'review')}\n\n")
        for r in rows:
            f.write(f"- [{r['action']}] `{r['folder_path']}` — {r['file_count']} files ({r['reason']})\n")
        f.write(f"\nExecute: `python3 -m src.apply --plan reports/review_cleanup_plan_{when}.csv --execute --confirm`\n")
    return csv_path, md_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Review-folder cleanup plan (dry-run, offline)")
    parser.add_argument("--input-json", help="Inventory cache (default: latest in reports/)")
    parser.add_argument("--output-dir", default="reports")
    args = parser.parse_args(argv)

    print("Review cleanup plan (dry-run, offline)\n")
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
    rows = build_review_cleanup_plan(analysis["enriched_files"], analysis["folder_stats"])
    csv_path, md_path = write_plan(rows, args.output_dir)
    print(f"Trash empties: {sum(1 for r in rows if r['action'] == 'trash_proposed')}  "
          f"Move to {GROUP_TARGET}: {sum(1 for r in rows if r['action'] == 'move_proposed')}  "
          f"Review: {sum(1 for r in rows if r['action'] == 'review')}")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
