"""New top-level folder delta plan (dry-run, offline from inventory caches).

Compares the newest inventory cache with the previous one and proposes
topic moves (topics.yaml) only for OWNED TOP-LEVEL folders that are new
since the previous audit. Folders that already existed are left alone,
so re-running this after organizing is a no-op. Execute via src.apply.
"""
import argparse
import glob
import json
import os
from datetime import date

from .classify import load_rules
from .inventory import analyze
from .topics import REVIEW_TOPIC, load_topic_rules, match_topic


def _top_folder_names(analysis):
    return {
        r["name"] for r in analysis["enriched_files"]
        if r["category"] == "Folder" and r.get("is_owned", True)
        and "/" not in (r.get("path") or "")
    }


def build_delta_plan(new_files, old_files, categories, overrides, topics):
    """Rows for top-level folders present in new but not old caches."""
    new_a = analyze(new_files, categories)
    old_a = analyze(old_files, categories)
    old_names = _top_folder_names(old_a)
    stats_by_id = {s["folder_id"]: s for s in new_a["folder_stats"]}
    rows = []
    for r in new_a["enriched_files"]:
        if r["category"] != "Folder" or not r.get("is_owned", True):
            continue
        path = r.get("path") or ""
        if "/" in path or r["name"] in old_names:
            continue
        stats = stats_by_id.get(r["id"], {"file_count": 0, "size_bytes": 0})
        topic, reason = match_topic(r["name"], overrides, topics)
        if stats["file_count"] == 0:
            action = "review"
            reason += "; empty folder"
        elif topic == REVIEW_TOPIC:
            action = "review"
        else:
            action = "move_proposed"
        rows.append({
            "action": action, "target_type": "folder", "folder_id": r["id"],
            "file_name": r["name"], "folder_path": path, "topic": topic,
            "target_folder": topic, "file_count": stats["file_count"],
            "size_bytes": stats["size_bytes"],
            "reason": f"new top-level folder since previous audit; {reason}",
        })
    rows.sort(key=lambda x: (x["topic"], -x["file_count"], x["folder_path"]))
    return rows


def write_plan(rows, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"new_folders_plan_{when}.csv")
    import csv as _csv
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = _csv.DictWriter(f, fieldnames=[
            "action", "target_type", "folder_id", "file_name", "folder_path",
            "topic", "target_folder", "file_count", "size_bytes", "reason"])
        writer.writeheader()
        writer.writerows(rows)
    md_path = os.path.join(output_dir, f"new_folders_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# New Top-Level Folders Plan (dry-run) - {when}\n\n")
        f.write(f"- Proposed moves: {sum(1 for r in rows if r['action'] == 'move_proposed')}\n")
        f.write(f"- Review-only: {sum(1 for r in rows if r['action'] == 'review')}\n\n")
        for r in rows:
            f.write(f"- [{r['action']}] `{r['folder_path']}` -> `{r['target_folder']}` "
                    f"({r['file_count']} files; {r['reason']})\n")
        f.write("\nExecute: python3 -m src.apply --plan reports/new_folders_plan_"
                f"{when}.csv --execute --confirm\n")
    return csv_path, md_path


def _inventory_candidates(directory, account):
    hits = sorted(glob.glob(os.path.join(directory, account, "inventory_*.json")))
    if not hits and account == "main":
        hits = sorted(glob.glob(os.path.join(directory, "inventory_*.json")))
    return hits


def _load(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data["files"] if isinstance(data, dict) else data


def main(argv=None):
    parser = argparse.ArgumentParser(description="New top-level folders delta plan (dry-run, offline)")
    parser.add_argument("--input-json", help="Newest inventory cache")
    parser.add_argument("--previous-json", help="Previous inventory cache (default: the one before --input-json)")
    parser.add_argument("--output-dir", default="reports")
    parser.add_argument("--account", default="main")
    parser.add_argument("--topics", help="topics.yaml path (default: project topics.yaml)")
    args = parser.parse_args(argv)

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = _inventory_candidates(args.output_dir, args.account)
    input_path = args.input_json or (candidates[-1] if candidates else None)
    if not input_path or not os.path.exists(input_path):
        print("No inventory cache found. Run an audit first.")
        return 2
    if args.previous_json:
        previous_path = args.previous_json
    else:
        ordered = candidates or sorted(glob.glob(os.path.join(
            os.path.dirname(os.path.abspath(input_path)), "inventory_*.json")))
        try:
            idx = ordered.index(input_path)
            previous_path = ordered[idx - 1] if idx > 0 else None
        except ValueError:
            previous_path = ordered[-2] if len(ordered) >= 2 else None
    if not previous_path or not os.path.exists(previous_path):
        print("No previous inventory cache to compare against. "
              "Run an audit now, organize, then audit again and re-run this plan.")
        return 2

    overrides, topics = load_topic_rules(args.topics or os.path.join(root, "topics.yaml"))
    categories = load_rules(os.path.join(root, "rules.yaml"))
    rows = build_delta_plan(_load(input_path), _load(previous_path),
                            categories, overrides, topics)
    csv_path, md_path = write_plan(rows, args.output_dir)
    print(f"New top-level folders since {os.path.basename(previous_path)}: {len(rows)} "
          f"({sum(1 for r in rows if r['action'] == 'move_proposed')} proposed moves)")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
