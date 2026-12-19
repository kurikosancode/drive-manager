"""Folder statistics + merge-candidate detection (report-only).

Your existing folders are mostly intentional, so this module never
proposes moves on its own merit — it ranks *suspiciously similar*
folders (similar name AND/OR similar contents) with human-readable
reasons, so you can decide which ones to combine into a bigger folder.
"""
import difflib
import os
import re
from collections import Counter, defaultdict

from .classify import FOLDER_MIME

_STOPWORDS = {"new", "folder", "untitled", "misc", "stuff", "files", "file", "the", "a", "an"}
_WORD_RE = re.compile(r"[a-z0-9]+")
_COPY_SUFFIX_RE = re.compile(r"\s*\(\d+\)\s*$|\s*-\s*copy\s*$|\s+copy\s*$", re.IGNORECASE)


def _singularize(word):
    if word.endswith("ies") and len(word) > 3:
        return word[:-3] + "y"
    if word.endswith("ses") and len(word) > 3:
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 2:
        return word[:-1]
    return word


def name_tokens(name):
    """Normalized tokens: lowercase, singularized, filler words removed."""
    cleaned = _COPY_SUFFIX_RE.sub("", name or "").lower()
    tokens = _WORD_RE.findall(cleaned)
    return {_singularize(t) for t in tokens if t not in _STOPWORDS}


def normalize_folder_name(name):
    cleaned = _COPY_SUFFIX_RE.sub("", name or "").lower()
    tokens = [_singularize(t) for t in _WORD_RE.findall(cleaned) if t not in _STOPWORDS]
    return " ".join(tokens)


def _file_tokens(names):
    tokens = set()
    for n in names:
        stem = os.path.splitext(n or "")[0]
        tokens |= name_tokens(stem)
    return tokens


def _size(f):
    try:
        return int(f.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def compute_folder_stats(files, category_by_id, path_by_id):
    """Per-folder recursive stats: counts, size, dominant category, tokens."""
    folders = [f for f in files if f.get("mimeType") == FOLDER_MIME]

    children = defaultdict(list)
    for f in files:
        parents = f.get("parents") or []
        children[parents[0] if parents else "root"].append(f)

    memo = {}

    def aggregate(folder_id, seen):
        if folder_id in memo:
            return memo[folder_id]
        if folder_id in seen:  # cycle guard
            return None
        seen = seen | {folder_id}
        agg = {
            "file_count": 0,
            "subfolder_count": 0,
            "size_bytes": 0,
            "direct_file_count": 0,
            "categories": Counter(),
            "extensions": Counter(),
            "file_names": [],
        }
        for child in children.get(folder_id, []):
            if child.get("mimeType") == FOLDER_MIME:
                agg["subfolder_count"] += 1
                sub = aggregate(child["id"], seen)
                if sub:
                    agg["file_count"] += sub["file_count"]
                    agg["subfolder_count"] += sub["subfolder_count"]
                    agg["size_bytes"] += sub["size_bytes"]
                    agg["categories"].update(sub["categories"])
                    agg["extensions"].update(sub["extensions"])
                    agg["file_names"].extend(sub["file_names"])
            else:
                agg["file_count"] += 1
                agg["direct_file_count"] += 1
                agg["size_bytes"] += _size(child)
                agg["categories"][category_by_id.get(child.get("id"), "10_Other_Unsorted")] += 1
                ext = os.path.splitext(child.get("name") or "")[1].lower()
                if ext:
                    agg["extensions"][ext] += 1
                agg["file_names"].append(child.get("name") or "")
        memo[folder_id] = agg
        return agg

    stats = []
    for folder in folders:
        agg = aggregate(folder["id"], set()) or {
            "file_count": 0, "subfolder_count": 0, "size_bytes": 0,
            "direct_file_count": 0, "categories": Counter(),
            "extensions": Counter(), "file_names": [],
        }
        parents = folder.get("parents") or []
        stats.append(
            {
                "folder_id": folder["id"],
                "name": folder.get("name"),
                "path": path_by_id.get(folder["id"], folder.get("name") or ""),
                "parent_id": parents[0] if parents else "root",
                "file_count": agg["file_count"],
                "direct_file_count": agg["direct_file_count"],
                "subfolder_count": agg["subfolder_count"],
                "size_bytes": agg["size_bytes"],
                "empty": agg["file_count"] == 0 and agg["subfolder_count"] == 0,
                "dominant_category": agg["categories"].most_common(1)[0][0]
                if agg["categories"]
                else None,
                "top_extensions": [e for e, _ in agg["extensions"].most_common(3)],
                "filename_tokens": sorted(_file_tokens(agg["file_names"])),
            }
        )
    return stats


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


_JUNK_SEGMENTS = {"venv", ".venv", "site-packages", "__pycache__", ".git", "node_modules", ".idea", "lib", "scripts"}


def _is_merge_worthy(path):
    """Only meaningful folders: top 2 levels, outside generated-code trees.

    Deep venv/site-packages internals produce thousands of spurious
    'similar folder' pairs (every venv copy looks alike), so they are
    excluded from merge analysis entirely.
    """
    segments = [s.strip().lower() for s in (path or "").split("/") if s.strip()]
    if not segments or len(segments) > 2:
        return False
    return not any(seg in _JUNK_SEGMENTS for seg in segments)


def find_merge_candidates(stats, name_threshold=0.85, combined_threshold=0.6):
    """Candidate pairs only — a human decides. Reasons explain each score."""
    stats = [s for s in stats if _is_merge_worthy(s["path"])]
    pairs = []
    for i in range(len(stats)):
        for j in range(i + 1, len(stats)):
            a, b = stats[i], stats[j]
            if a["empty"] and b["empty"]:
                continue  # both-empty goes to the empty-folder list instead

            norm_a, norm_b = normalize_folder_name(a["name"]), normalize_folder_name(b["name"])
            tok_a, tok_b = name_tokens(a["name"]), name_tokens(b["name"])
            jacc = _jaccard(tok_a, tok_b)
            ratio = difflib.SequenceMatcher(None, norm_a, norm_b).ratio() if norm_a and norm_b else 0.0
            name_score = 1.0 if norm_a and norm_a == norm_b else max(jacc, ratio)

            cat_score = 1.0 if a["dominant_category"] and a["dominant_category"] == b["dominant_category"] else 0.0
            ext_score = _jaccard(set(a["top_extensions"]), set(b["top_extensions"]))
            tok_score = _jaccard(set(a["filename_tokens"]), set(b["filename_tokens"]))
            content_parts = [s for s in (cat_score, ext_score, tok_score) if s > 0]
            content_score = sum(content_parts) / len(content_parts) if content_parts else 0.0

            combined = round(0.65 * name_score + 0.35 * content_score, 3)
            same_parent = a["parent_id"] == b["parent_id"]
            nested = a["path"].startswith(b["path"] + "/") or b["path"].startswith(a["path"] + "/")

            is_candidate = name_score >= name_threshold or (
                name_score >= 0.5 and combined >= combined_threshold
            ) or (norm_a and norm_a == norm_b)
            if not is_candidate:
                continue

            reasons = []
            if norm_a and norm_a == norm_b:
                reasons.append(f"names identical after normalization ('{norm_a}')")
            else:
                reasons.append(f"similar names (score {name_score:.2f})")
            if same_parent:
                reasons.append("siblings under the same parent")
            if nested:
                reasons.append("one folder is nested inside the other")
            if cat_score:
                reasons.append(f"same dominant type ({a['dominant_category']})")
            if ext_score >= 0.5:
                reasons.append("overlapping file extensions")
            if tok_score >= 0.3:
                reasons.append("filenames share vocabulary")

            pairs.append(
                {
                    "folder_a": a["name"], "path_a": a["path"], "id_a": a["folder_id"],
                    "files_a": a["file_count"],
                    "folder_b": b["name"], "path_b": b["path"], "id_b": b["folder_id"],
                    "files_b": b["file_count"],
                    "name_score": round(name_score, 3),
                    "content_score": round(content_score, 3),
                    "combined_score": combined,
                    "same_parent": same_parent,
                    "nested": nested,
                    "reasons": reasons,
                }
            )
    pairs.sort(key=lambda p: p["combined_score"], reverse=True)
    return pairs


def group_candidates(pairs):
    """Connected components: A~B and B~C -> one proposed merged group."""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_id = {}
    for p in pairs:
        for side in ("a", "b"):
            fid = p[f"id_{side}"]
            by_id[fid] = {"folder_id": fid, "name": p[f"folder_{side}"], "path": p[f"path_{side}"], "files": p[f"files_{side}"]}
        ra, rb = find(p["id_a"]), find(p["id_b"])
        if ra != rb:
            parent[ra] = rb

    groups = defaultdict(list)
    for fid, info in by_id.items():
        groups[find(fid)].append(info)
    return [sorted(m, key=lambda x: x["path"]) for m in groups.values() if len(m) > 1]
