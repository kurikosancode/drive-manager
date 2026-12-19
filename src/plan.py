"""Phase 2: dry-run venv purge plan (offline, from inventory cache).

Identifies regenerable junk subtrees (venv / .venv / node_modules /
__pycache__) and proposes ONE row per subtree root for later trashing.
`site-packages` folders outside a venv are flagged review-only.

This module never touches Drive. The CSV it writes is the contract a
future apply phase executes - delete rows or set action=skip to veto.

Usage:
    python -m src.plan                       # latest reports/inventory_*.json
    python -m src.plan --input-json FILE     # explicit cache file
"""
import argparse
import csv
import glob
import os
from collections import defaultdict
from datetime import date

from .classify import FOLDER_MIME
from .folders import compute_folder_stats
from .inventory import _human_size, build_paths

# Folder names whose entire subtree is regenerable junk.
TIER_A_TRIGGERS = {"venv", ".venv", "node_modules", "__pycache__"}
# Flagged for human review, never proposed automatically.
TIER_B_TRIGGERS = {"site-packages"}


def _parent_id(f, by_id):
    parents = f.get("parents") or []
    pid = parents[0] if parents else None
    return pid if pid in by_id else None


def _ancestors(folder, by_id):
    seen = set()
    pid = _parent_id(folder, by_id)
    while pid and pid not in seen:
        seen.add(pid)
        parent = by_id[pid]
        yield parent
        pid = _parent_id(parent, by_id)


def find_junk_roots(files, path_by_id, category_by_id, exclude_names=frozenset()):
    """Topmost junk-triggered folders. Descendants of a root are not listed."""
    by_id = {f["id"]: f for f in files if f.get("id")}
    folders = [f for f in files if f.get("mimeType") == FOLDER_MIME]
    stats_by_id = {s["folder_id"]: s for s in compute_folder_stats(files, category_by_id, path_by_id)}

    children = defaultdict(list)
    for f in files:
        pid = _parent_id(f, by_id)
        if pid:
            children[pid].append(f)

    def descendant_files(folder_id):
        out = []
        stack = list(children.get(folder_id, []))
        seen = set()
        while stack:
            cur = stack.pop()
            if cur.get("id") in seen:
                continue
            seen.add(cur.get("id"))
            if cur.get("mimeType") != FOLDER_MIME:
                out.append(cur)
            stack.extend(children.get(cur.get("id"), []))
        return out

    def has_ancestor_named(folder, names):
        return any((a.get("name") or "").strip().lower() in names for a in _ancestors(folder, by_id))

    rows = []
    for folder in folders:
        name = (folder.get("name") or "").strip().lower()
        path = path_by_id.get(folder["id"], folder.get("name") or "")

        if name in TIER_A_TRIGGERS and not has_ancestor_named(folder, TIER_A_TRIGGERS):
            tier, action = "A", "trash"
            reason = f"'{name}' subtree is regenerable"
        elif name in TIER_B_TRIGGERS and not has_ancestor_named(folder, TIER_A_TRIGGERS | TIER_B_TRIGGERS):
            tier, action = "B", "review"
            reason = "site-packages outside a venv - verify before removing"
        else:
            continue

        if name in exclude_names or any(
            seg.strip().lower() in exclude_names for seg in path.split("/")
        ):
            tier, action = "B", "review"
            reason += "; matches exclude_folder_names in config.yaml"

        stats = stats_by_id.get(folder["id"], {"file_count": 0, "size_bytes": 0})
        descendants = descendant_files(folder["id"])
        rows.append(
            {
                "action": action,
                "tier": tier,
                "subtree_path": path,
                "folder_id": folder["id"],
                "trigger": name,
                "file_count": stats["file_count"],
                "size_bytes": stats["size_bytes"],
                "contains_shared": any(d.get("shared") for d in descendants)
                or bool(folder.get("shared")),
                "reason": reason,
            }
        )

    rows.sort(key=lambda r: (r["tier"], -r["file_count"], r["subtree_path"]))
    return rows


def build_plan(files, exclude_names=frozenset()):
    """files: raw or enriched inventory entries. Returns plan rows."""
    from .classify import classify_file, load_rules

    paths = build_paths(files)
    rules_path = os.path.join(os.path.dirname(__file__), "..", "rules.yaml")
    try:
        categories = load_rules(rules_path)
    except Exception:
        categories = None
    if categories:
        category_by_id = {f.get("id"): classify_file(f, categories) for f in files}
    else:
        category_by_id = {f.get("id"): f.get("category", "10_Other_Unsorted") for f in files}
    return find_junk_roots(files, paths, category_by_id, exclude_names)


def write_plan(rows, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"venv_purge_plan_{when}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["action", "tier", "subtree_path", "folder_id", "trigger",
                        "file_count", "size_bytes", "contains_shared", "reason"],
        )
        writer.writeheader()
        writer.writerows(rows)

    tier_a = [r for r in rows if r["tier"] == "A"]
    tier_b = [r for r in rows if r["tier"] == "B"]
    a_files = sum(r["file_count"] for r in tier_a)
    a_size = sum(r["size_bytes"] for r in tier_a)

    lines = [
        f"# Venv Purge Plan (dry-run) - {when}",
        "",
        "> DRY RUN ONLY. Nothing has been trashed. Review/edit the CSV, then approve.",
        "",
        "## Summary",
        "",
        f"- Tier A (proposed trash): **{len(tier_a)} subtrees, {a_files} files, {_human_size(a_size)}**",
        f"- Tier B (review only, not proposed): {len(tier_b)} subtrees, "
        f"{sum(r['file_count'] for r in tier_b)} files",
        f"- Subtrees containing shared items: {sum(1 for r in rows if r['contains_shared'])} "
        "(check ownership before approving those rows)",
        "",
        "## Largest proposed subtrees",
        "",
        "| Subtree | Files | Size | Trigger |",
        "|---|---|---|---|",
    ]
    for r in tier_a[:20]:
        lines.append(
            f"| {r['subtree_path']} | {r['file_count']} | {_human_size(r['size_bytes'])} | {r['trigger']} |"
        )
    lines += [
        "",
        "## How to approve / veto",
        "",
        "1. Open `venv_purge_plan_<date>.csv`. Rows with `action=trash` are proposed.",
        "2. Delete a row (or set `action=skip`) to keep that subtree.",
        "3. Rows with `action=review` (Tier B) are NOT proposed - leave them unless you decide otherwise.",
        "4. Tell me you're ready: Phase 3 (apply) will re-verify each folder on Drive,",
        "   move it to Trash (recoverable 30 days), and log every action for undo.",
        "",
        "Full row list is in the CSV.",
        "",
    ]
    md_path = os.path.join(output_dir, f"venv_purge_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return csv_path, md_path


def _latest_inventory(output_dir):
    candidates = sorted(glob.glob(os.path.join(output_dir, "inventory_*.json")))
    return candidates[-1] if candidates else None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Dry-run venv purge plan (Phase 2, offline)")
    parser.add_argument("--input-json", help="Inventory cache JSON (default: latest in reports/)")
    parser.add_argument("--output-dir", default="reports")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args(argv)

    import json

    exclude_names = frozenset()
    if os.path.exists(args.config):
        import yaml

        with open(args.config, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        exclude_names = frozenset(
            str(x).strip().lower() for x in (cfg.get("exclude_folder_names") or [])
        )

    input_path = args.input_json or _latest_inventory(args.output_dir)
    if not input_path or not os.path.exists(input_path):
        print("No inventory cache found. Run `python -m src.inventory` first.")
        return 2

    print(f"Phase 2 - dry-run plan from {input_path} (no Drive access)\n")
    with open(input_path, encoding="utf-8") as f:
        data = json.load(f)
    files = data["files"] if isinstance(data, dict) else data

    rows = build_plan(files, exclude_names)
    csv_path, md_path = write_plan(rows, args.output_dir)

    tier_a = [r for r in rows if r["tier"] == "A"]
    print(f"Tier A (proposed trash): {len(tier_a)} subtrees, "
          f"{sum(r['file_count'] for r in tier_a)} files, "
          f"{_human_size(sum(r['size_bytes'] for r in tier_a))}")
    print(f"Tier B (review only): {len(rows) - len(tier_a)} subtrees")
    print(f"\nCSV: {csv_path}\nMD:  {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
