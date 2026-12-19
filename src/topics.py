"""Topic organizing plan (v2, dry-run, offline from inventory cache).

Groups owned TOP-LEVEL folders under flat topic parents at My Drive root
(e.g. Coding_Projects/, Ringo_Projects/, School/). Folders move whole -
files inside a project keep their structure and inherit its topic.
Unmatched folders are review-only (never proposed). Empty folders review-only.

Execute proposed moves via src.apply (folder-move support + undo log).
Rules live in topics.yaml (overrides first, then keyword topics in order).
"""
import argparse
import csv
import glob
import json
import os
from collections import Counter, defaultdict
from datetime import date

from .classify import load_rules
from .inventory import _human_size, analyze

REVIEW_TOPIC = "Unsorted_Review"


def load_topic_rules(path):
    if not os.path.exists(path):
        return {}, []
    import yaml

    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    overrides = {str(k).strip().lower(): v for k, v in (data.get("overrides") or {}).items()}
    topics = [(name, list(kws)) for name, kws in (data.get("topics") or {}).items()]
    return overrides, topics


def match_topic(folder_name, overrides, topics):
    """Return (topic, reason) or (REVIEW_TOPIC, 'no rule matched')."""
    lower = (folder_name or "").strip().lower()
    if lower in overrides:
        return overrides[lower], f"explicit override for '{folder_name}'"
    for topic, keywords in topics:
        for kw in keywords:
            kw = str(kw)
            if kw.startswith("="):
                if lower == kw[1:].strip().lower():
                    return topic, f"exact name match '{kw[1:]}'"
            elif kw.strip().lower() in lower:
                return topic, f"name contains '{kw}'"
    return REVIEW_TOPIC, "no topic rule matched - review manually"


def build_topic_plan(enriched, folder_stats, overrides, topics):
    """enriched: analyzed inventory rows. Returns (rows, by_topic counters)."""
    stats_by_id = {s["folder_id"]: s for s in folder_stats}
    rows = []
    for r in enriched:
        if r["category"] != "Folder" or not r.get("is_owned", True):
            continue
        path = r.get("path") or ""
        if "/" in path:
            continue  # top-level folders only
        stats = stats_by_id.get(r["id"], {"file_count": 0, "size_bytes": 0})
        topic, reason = match_topic(r["name"], overrides, topics)
        if stats["file_count"] == 0:
            rows.append({
                "action": "review", "target_type": "folder", "folder_id": r["id"],
                "file_name": r["name"], "folder_path": path, "topic": topic,
                "target_folder": topic, "file_count": 0, "size_bytes": 0,
                "reason": "empty folder - review (topic guess only)",
            })
        elif topic == REVIEW_TOPIC:
            rows.append({
                "action": "review", "target_type": "folder", "folder_id": r["id"],
                "file_name": r["name"], "folder_path": path, "topic": topic,
                "target_folder": topic, "file_count": stats["file_count"],
                "size_bytes": stats["size_bytes"], "reason": reason,
            })
        else:
            rows.append({
                "action": "move_proposed", "target_type": "folder", "folder_id": r["id"],
                "file_name": r["name"], "folder_path": path, "topic": topic,
                "target_folder": topic, "file_count": stats["file_count"],
                "size_bytes": stats["size_bytes"], "reason": reason,
            })
    rows.sort(key=lambda x: (x["topic"], -x["file_count"], x["folder_path"]))
    return rows


def write_plan(rows, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"topic_plan_{when}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["action", "target_type", "folder_id", "file_name", "folder_path",
                        "topic", "target_folder", "file_count", "size_bytes", "reason"],
        )
        writer.writeheader()
        writer.writerows(rows)

    proposed = [r for r in rows if r["action"] == "move_proposed"]
    by_topic = defaultdict(list)
    for r in rows:
        by_topic[r["topic"]].append(r)

    lines = [
        f"# Topic Organizing Plan (dry-run) - {when}",
        "",
        "> DRY RUN ONLY. Nothing moved. Top-level owned folders grouped under topic parents.",
        "",
        f"- Proposed moves: **{len(proposed)} folders** into "
        f"{len(set(r['topic'] for r in proposed))} topics "
        f"({sum(r['file_count'] for r in proposed)} files inside them)",
        f"- Review-only: {sum(1 for r in rows if r['action'] == 'review')} folders "
        f"(unmatched or empty - not proposed)",
        "",
        "## Proposed grouping",
        "",
    ]
    for topic in sorted(by_topic):
        members = by_topic[topic]
        moves = [m for m in members if m["action"] == "move_proposed"]
        lines.append(f"### {topic}/" + ("" if moves else " (review only)"))
        lines.append("")
        for m in sorted(members, key=lambda x: -x["file_count"]):
            tag = "move" if m["action"] == "move_proposed" else "review"
            lines.append(
                f"- `{m['folder_path']}` — {m['file_count']} files, "
                f"{_human_size(m['size_bytes'])} [{tag}] ({m['reason']})"
            )
        lines.append("")
    lines += [
        "## How to approve / veto",
        "",
        "1. Open the CSV. Delete rows (or set action=skip) to keep a folder at root.",
        "   To move a review folder anyway, set its action=move_proposed and fix target_folder if needed.",
        "2. Edit `topics.yaml` to reassign topics, then re-run `python -m src.topics` to regenerate.",
        "3. Execute:",
        f"   `python -m src.apply --plan reports\\topic_plan_{when}.csv --execute --confirm`",
        "4. Undo (folders move back to root): `python -m src.undo --log <apply log> --execute --confirm`",
        "",
        "Full row list is in the CSV.",
        "",
    ]
    md_path = os.path.join(output_dir, f"topic_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return csv_path, md_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Topic organizing plan (dry-run, offline)")
    parser.add_argument("--input-json", help="Inventory cache (default: latest in reports/)")
    parser.add_argument("--output-dir", default="reports")
    parser.add_argument("--rules", default=None, help="topics.yaml path (default: project topics.yaml)")
    args = parser.parse_args(argv)

    print("Topic plan (dry-run, offline)\n")
    input_path = args.input_json
    if not input_path:
        candidates = sorted(glob.glob(os.path.join(args.output_dir, "inventory_*.json")))
        input_path = candidates[-1] if candidates else None
    if not input_path or not os.path.exists(input_path):
        print("No inventory cache found. Run `python -m src.inventory` first.")
        return 2

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    overrides, topics = load_topic_rules(args.rules or os.path.join(root, "topics.yaml"))

    with open(input_path, encoding="utf-8") as f:
        data = json.load(f)
    files = data["files"] if isinstance(data, dict) else data
    analysis = analyze(files, load_rules(os.path.join(root, "rules.yaml")))
    rows = build_topic_plan(analysis["enriched_files"], analysis["folder_stats"], overrides, topics)
    csv_path, md_path = write_plan(rows, args.output_dir)

    proposed = [r for r in rows if r["action"] == "move_proposed"]
    by_topic = Counter(r["topic"] for r in proposed)
    print(f"Proposed: {len(proposed)} folders -> {dict(by_topic)}")
    print(f"Review-only: {sum(1 for r in rows if r['action'] == 'review')} folders")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
