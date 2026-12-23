"""Empty-folder sweep plan (dry-run, offline from inventory cache).

Proposes trashing owned folders whose recursive file count is zero
(husks left behind by the purges/dedupe). Deepest folders first so
children go before parents. Folders inside a .git tree are review-only
(repo structure - a human decides). Top-level topic/type containers are
never proposed.
"""
import argparse
import csv
import glob
import json
import os
from collections import Counter
from datetime import date

from .classify import load_rules
from .inventory import analyze

PROTECTED_TOP = {
    "Coding_Projects", "Ringo_Projects", "School", "Media_Assets", "Personal",
    "Downloads_Archives", "Unsorted_Review",
    "01_Photos_Images", "02_Videos", "03_Audio_Music", "04_Documents_PDFs",
    "05_Spreadsheets", "08_Code_Data", "09_Installers", "Google_Docs", "Google_Sheets",
}


def build_empty_sweep_plan(enriched, folder_stats):
    stats_by_id = {s["folder_id"]: s for s in folder_stats}
    rows = []
    for r in enriched:
        if r["category"] != "Folder" or not r.get("is_owned", True):
            continue
        path = r.get("path") or ""
        if "/" not in path and path in PROTECTED_TOP:
            continue
        stats = stats_by_id.get(r["id"], {"file_count": 1})
        if stats["file_count"] != 0:
            continue
        segments = [s.strip().lower() for s in path.split("/")]
        if ".git" in segments:
            action, reason = "review", "inside .git tree - repo husk, review manually"
        elif "__pycache__" in segments:
            action, reason = "trash_proposed", "__pycache__ husk"
        else:
            action, reason = "trash_proposed", "empty folder husk (contents purged/deduped)"
        rows.append({
            "action": action,
            "target_type": "folder",
            "folder_id": r["id"],
            "file_name": r["name"],
            "folder_path": path,
            "target_folder": "",
            "file_count": 0,
            "size_bytes": 0,
            "depth": path.count("/") + 1,
            "reason": reason,
        })
    # deepest first by path depth (children before parents), then path
    rows.sort(key=lambda x: (-x["depth"], x["folder_path"]))
    return rows


def write_plan(rows, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"empty_sweep_plan_{when}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["action", "target_type", "folder_id", "file_name", "folder_path",
                        "target_folder", "file_count", "size_bytes", "depth", "reason"],
        )
        writer.writeheader()
        writer.writerows(rows)

    proposed = [r for r in rows if r["action"] == "trash_proposed"]
    reasons = Counter(r["reason"] for r in rows)
    lines = [
        f"# Empty-Folder Sweep Plan (dry-run) - {when}",
        "",
        "> DRY RUN ONLY. Nothing trashed. Owned folders with zero files inside (recursively).",
        "",
        f"- Proposed Trash: **{len(proposed)}** empty folders",
        f"- Review-only (.git internals): {sum(1 for r in rows if r['action'] == 'review')}",
        "",
        "## Breakdown by reason",
        "",
    ]
    for reason, n in reasons.most_common():
        lines.append(f"- {reason}: {n}")
    lines += [
        "",
        "Execution is deepest-first (children before parents).",
        "To veto a folder, delete its row or set action=skip in the CSV.",
        "",
        f"Execute: `python3 -m src.apply --plan reports/empty_sweep_plan_{when}.csv --execute --confirm`",
        "Undo: `python -m src.undo --log <apply log> --execute --confirm` (Trash, 30 days).",
        "",
        "Full row list is in the CSV.",
        "",
    ]
    md_path = os.path.join(output_dir, f"empty_sweep_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return csv_path, md_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Empty-folder sweep plan (dry-run, offline)")
    parser.add_argument("--input-json", help="Inventory cache (default: latest in reports/)")
    parser.add_argument("--output-dir", default="reports")
    args = parser.parse_args(argv)

    print("Empty-folder sweep plan (dry-run, offline)\n")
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
    rows = build_empty_sweep_plan(analysis["enriched_files"], analysis["folder_stats"])
    csv_path, md_path = write_plan(rows, args.output_dir)
    print(f"Proposed Trash: {sum(1 for r in rows if r['action'] == 'trash_proposed')}  "
          f"Review (.git): {sum(1 for r in rows if r['action'] == 'review')}")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
