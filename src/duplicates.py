"""Duplicate detection (report-only in v1; nothing is deleted here).

Exact duplicates: same md5Checksum + size (binary files).
Probable duplicates: same normalized name + size, no md5
(typically Google-native Docs/Sheets, which have no checksum) — flagged
for manual review, never auto-grouped as certain.
"""
import os
import re

_SUFFIX_RE = re.compile(
    r"\s*\(\d+\)\s*$|\s*-\s*copy\s*$|\s+copy\s*$|\s*-\s*copy\s*\(\d+\)\s*$",
    re.IGNORECASE,
)


def _size(f):
    try:
        return int(f.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def normalize_name(name):
    stem, ext = os.path.splitext(name or "")
    stem = _SUFFIX_RE.sub("", stem).strip().lower()
    stem = re.sub(r"[\s_\-]+", " ", stem).strip()
    return f"{stem}{ext.lower()}"


def proposed_suffix_name(name, index):
    """'report.pdf', 1 -> 'report (1).pdf' (strips any existing copy suffix)."""
    stem, ext = os.path.splitext(name or "")
    stem = _SUFFIX_RE.sub("", stem).strip()
    return f"{stem} ({index}){ext}"


def _keeper(files):
    """Oldest by createdTime wins; missing dates sort last."""
    return sorted(files, key=lambda f: (f.get("createdTime") or "9999", f.get("id") or ""))[0]


def _group(files, keyfn, kind):
    groups = {}
    for f in files:
        if f.get("mimeType") == "application/vnd.google-apps.folder":
            continue
        key = keyfn(f)
        if key is None:
            continue
        groups.setdefault(key, []).append(f)

    out = []
    for key, members in groups.items():
        if len(members) < 2:
            continue
        keeper = _keeper(members)
        ordered = sorted(
            members, key=lambda f: (f.get("createdTime") or "9999", f.get("id") or "")
        )
        suffix_counter = 0
        member_rows = []
        for m in ordered:
            is_keeper = m.get("id") == keeper.get("id")
            if is_keeper:
                proposed = m.get("name")
            else:
                suffix_counter += 1
                proposed = proposed_suffix_name(m.get("name"), suffix_counter)
            member_rows.append(
                {
                    "id": m.get("id"),
                    "name": m.get("name"),
                    "size": _size(m),
                    "createdTime": m.get("createdTime"),
                    "is_keeper": is_keeper,
                    "proposed_name": proposed,
                }
            )
        out.append(
            {
                "kind": kind,
                "key": str(key),
                "keeper_id": keeper.get("id"),
                "keeper_name": keeper.get("name"),
                "wasted_bytes": _size(keeper) * (len(members) - 1),
                "files": member_rows,
            }
        )
    out.sort(key=lambda g: g["wasted_bytes"], reverse=True)
    return out


def find_exact_duplicates(files):
    return _group(
        files,
        lambda f: (f["md5Checksum"], _size(f)) if f.get("md5Checksum") and _size(f) > 0 else None,
        "exact",
    )


def find_probable_duplicates(files, exact_groups=None):
    """Name+size matches with no checksum — manual review only."""
    exact_ids = set()
    for g in exact_groups or []:
        for m in g["files"]:
            exact_ids.add(m["id"])
    candidates = [f for f in files if f.get("id") not in exact_ids and not f.get("md5Checksum")]
    return _group(
        candidates,
        lambda f: (normalize_name(f.get("name")), _size(f), f.get("mimeType"))
        if _size(f) > 0
        else None,
        "probable",
    )
