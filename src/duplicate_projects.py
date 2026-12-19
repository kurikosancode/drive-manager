"""Duplicate-project plan (dry-run, offline from inventory cache).

Finds top-level / second-level folders that look like copies of the same
project and verifies them with a content fingerprint:
- relative-path overlap (Jaccard over paths inside each folder)
- identical-content ratio over common paths (same size, same md5 when present)

Only folders owned by you are considered (shared-with-you is ignored).
Output rows propose keeping one folder per group; exact/near copies of the
keeper are marked trash_proposed, looser variants are review-only.
Nothing is touched here - Phase 3 apply can execute action=trash rows
from the CSV (--plan), with the same verification + undo log.
"""
import argparse
import csv
import glob
import json
import os
from collections import defaultdict
from datetime import date

from .classify import FOLDER_MIME, load_rules
from .inventory import _human_size, analyze


def _relpath_map(enriched, folder_path):
    prefix = folder_path.rstrip("/") + "/"
    out = {}
    for r in enriched:
        if r["category"] == "Folder" or not r.get("is_owned", True):
            continue
        path = r.get("path") or ""
        if path.startswith(prefix):
            out[path[len(prefix):]] = r
    return out


def _fingerprint(map_a, map_b):
    keys_a, keys_b = set(map_a), set(map_b)
    if not keys_a or not keys_b:
        return 0.0, 0.0, 0
    common = keys_a & keys_b
    jaccard = len(common) / len(keys_a | keys_b)
    identical = 0
    for k in common:
        a, b = map_a[k], map_b[k]
        if a.get("size_int") != b.get("size_int"):
            continue
        ma, mb = a.get("md5Checksum"), b.get("md5Checksum")
        if ma and mb and ma != mb:
            continue
        identical += 1
    ratio = identical / len(common) if common else 0.0
    return round(jaccard, 3), round(ratio, 3), len(common)


def _classify(jaccard, identical_ratio):
    if jaccard >= 0.75 and identical_ratio >= 0.9:
        return "exact_copy"
    if jaccard >= 0.45 and identical_ratio >= 0.7:
        return "near_copy"
    if jaccard >= 0.25 and identical_ratio >= 0.4:
        return "variant"
    return None


def build_duplicate_project_plan(enriched, merge_pairs, folder_stats):
    stats_by_path = {}
    for s in folder_stats:
        stats_by_path.setdefault(s["path"], s)
    folder_by_path = {}
    for r in enriched:
        if r["category"] == "Folder" and r.get("is_owned", True):
            folder_by_path.setdefault(r["path"], r)

    relpath_cache = {}

    def relmap(path):
        if path not in relpath_cache:
            relpath_cache[path] = _relpath_map(enriched, path)
        return relpath_cache[path]

    # verified edges between candidate folders
    edges = {}  # (path_a, path_b) sorted -> dict
    for p in merge_pairs:
        pa, pb = p["path_a"], p["path_b"]
        if pa not in folder_by_path or pb not in folder_by_path:
            continue  # other-owned or unknown folder
        if pa.startswith(pb + "/") or pb.startswith(pa + "/"):
            continue  # nested folders are not project duplicates
        sa, sb = stats_by_path.get(pa), stats_by_path.get(pb)
        if not sa or not sb or sa["file_count"] < 5 or sb["file_count"] < 5:
            continue
        jaccard, identical, common = _fingerprint(relmap(pa), relmap(pb))
        kind = _classify(jaccard, identical)
        if not kind:
            continue
        key = tuple(sorted((pa, pb)))
        edges[key] = {
            "kind": kind, "jaccard": jaccard, "identical_ratio": identical,
            "common_paths": common,
        }

    # connected components over verified edges
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in edges:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    groups = defaultdict(list)
    for node in list(parent):
        groups[find(node)].append(node)

    rows = []
    group_list = []
    _rank = {"exact_copy": 3, "near_copy": 2, "variant": 1}

    def _edge_score(path):
        total = 0.0
        for (a, b), e in edges.items():
            if path in (a, b):
                total += _rank[e["kind"]] * e["jaccard"] * max(e["identical_ratio"], 0.01)
        return total

    for members in groups.values():
        if len(members) < 2:
            continue
        # keeper: member most strongly connected by verified copies
        # (exact copies anchor the group), then most files/size.
        members_sorted = sorted(
            members,
            key=lambda pth: (
                -_edge_score(pth),
                -stats_by_path[pth]["file_count"],
                -stats_by_path[pth]["size_bytes"],
                pth,
            ),
        )
        keeper = members_sorted[0]
        group_list.append({"keeper": keeper, "members": members_sorted})
        for path in members_sorted:
            stats = stats_by_path[path]
            if path == keeper:
                rows.append({
                    "action": "keep", "relation": "KEEPER", "folder_path": path,
                    "folder_id": folder_by_path[path]["id"],
                    "file_count": stats["file_count"], "size_bytes": stats["size_bytes"],
                    "evidence_vs_keeper": "-", "reason": "proposed keeper (strongest verified-copy links in group)",
                })
                continue
            edge = edges.get(tuple(sorted((path, keeper))))
            if edge and edge["kind"] in ("exact_copy", "near_copy"):
                rows.append({
                    "action": "trash_proposed", "relation": f"duplicate_of_keeper ({edge['kind']})",
                    "folder_path": path, "folder_id": folder_by_path[path]["id"],
                    "file_count": stats["file_count"], "size_bytes": stats["size_bytes"],
                    "evidence_vs_keeper": f"path_overlap={edge['jaccard']} identical={edge['identical_ratio']} common={edge['common_paths']}",
                    "reason": f"{edge['kind']} of keeper '{keeper}' - duplicate copy",
                })
            elif edge:
                rows.append({
                    "action": "review", "relation": f"variant_of_keeper ({edge['kind']})",
                    "folder_path": path, "folder_id": folder_by_path[path]["id"],
                    "file_count": stats["file_count"], "size_bytes": stats["size_bytes"],
                    "evidence_vs_keeper": f"path_overlap={edge['jaccard']} identical={edge['identical_ratio']} common={edge['common_paths']}",
                    "reason": "similar project variant - may be a different version, review manually",
                })
            else:
                rows.append({
                    "action": "review", "relation": "group_member", "folder_path": path,
                    "folder_id": folder_by_path[path]["id"],
                    "file_count": stats["file_count"], "size_bytes": stats["size_bytes"],
                    "evidence_vs_keeper": "-", "reason": "connected via another folder, no direct keeper match - review",
                })

    group_list.sort(key=lambda g: -sum(stats_by_path[m]["file_count"] for m in g["members"]))
    rows.sort(key=lambda r: (r["action"] != "keep", r["folder_path"]))
    return rows, group_list, edges


def write_plan(rows, groups, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"duplicate_projects_plan_{when}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["action", "relation", "folder_path", "folder_id", "file_count",
                        "size_bytes", "evidence_vs_keeper", "reason"],
        )
        writer.writeheader()
        writer.writerows(rows)

    proposed = [r for r in rows if r["action"] == "trash_proposed"]
    lines = [
        f"# Duplicate Projects Plan (dry-run) - {when}",
        "",
        "> DRY RUN ONLY. Nothing has been moved or trashed. Owned files only.",
        "",
        "## Summary",
        "",
        f"- Groups found: {len(groups)}",
        f"- Proposed Trash (exact/near copies of keeper): {len(proposed)} folders, "
        f"{sum(r['file_count'] for r in proposed)} files, {_human_size(sum(r['size_bytes'] for r in proposed))}",
        f"- Review-only (variants/chained): {sum(1 for r in rows if r['action'] == 'review')} folders",
        "",
        "## Groups",
        "",
    ]
    for i, g in enumerate(groups, 1):
        lines.append(f"### Group {i}: keeper `{g['keeper']}`")
        lines.append("")
        for m in g["members"]:
            row = next(r for r in rows if r["folder_path"] == m)
            lines.append(
                f"- `{m}` — {row['file_count']} files, {_human_size(row['size_bytes'])} "
                f"[{row['action']}] {row['evidence_vs_keeper']}"
            )
        lines.append("")
    lines += [
        "## How to approve / veto",
        "",
        "1. Open the CSV. `trash_proposed` rows are proposed; `keep`/`review` rows are not.",
        "2. To keep a folder, delete its row or set action=skip. To swap keeper, edit rows accordingly.",
        "3. When ready, Phase 3 executes trash rows via:",
        "   `python -m src.apply --plan reports\\duplicate_projects_plan_<date>.csv --execute --confirm`",
        "   (live re-verification + undo log included, Trash recoverable 30 days).",
        "",
    ]
    md_path = os.path.join(output_dir, f"duplicate_projects_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return csv_path, md_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Duplicate projects dry-run plan (offline)")
    parser.add_argument("--input-json", help="Inventory cache (default: latest in reports/)")
    parser.add_argument("--output-dir", default="reports")
    args = parser.parse_args(argv)

    print("Phase 2b - duplicate projects plan (dry-run, owned files only)\n")
    input_path = args.input_json
    if not input_path:
        candidates = sorted(glob.glob(os.path.join(args.output_dir, "inventory_*.json")))
        input_path = candidates[-1] if candidates else None
    if not input_path or not os.path.exists(input_path):
        print("No inventory cache found. Run `python -m src.inventory` first.")
        return 2

    with open(input_path, encoding="utf-8") as f:
        data = json.load(f)
    files = data["files"] if isinstance(data, dict) else data

    rules_path = os.path.join(os.path.dirname(__file__), "..", "rules.yaml")
    analysis = analyze(files, load_rules(rules_path))
    rows, groups, edges = build_duplicate_project_plan(
        analysis["enriched_files"], analysis["merge_pairs"], analysis["folder_stats"]
    )
    csv_path, md_path = write_plan(rows, groups, args.output_dir)

    proposed = [r for r in rows if r["action"] == "trash_proposed"]
    print(f"Groups: {len(groups)}  Verified edges: {len(edges)}")
    print(f"Proposed Trash: {len(proposed)} folders, {sum(r['file_count'] for r in proposed)} files, "
          f"{_human_size(sum(r['size_bytes'] for r in proposed))}")
    print(f"Review-only: {sum(1 for r in rows if r['action'] == 'review')} folders")
    print(f"\nCSV: {csv_path}\nMD:  {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
