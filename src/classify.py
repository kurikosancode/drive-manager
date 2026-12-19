"""File classification (v1: by type/extension).

Design note for v2 (topics): classify_file() is a pure function
file-dict -> category string, driven by rules.yaml. Topic classification
later only needs a new rule section + a pre-pass here; callers
(inventory/plan/apply) won't change.
"""
import os

FOLDER_MIME = "application/vnd.google-apps.folder"
FALLBACK = "10_Other_Unsorted"


def _extension(name):
    _, ext = os.path.splitext(name or "")
    return ext.lower()


def load_rules(path):
    """Load rules.yaml -> list of category dicts, in file order."""
    import yaml

    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    categories = data.get("categories") or []
    if not categories:
        raise ValueError(f"No categories found in {path}")
    return categories


def classify_file(file_entry, categories):
    """Return the category name for one Drive file entry."""
    mime = file_entry.get("mimeType") or ""
    if mime == FOLDER_MIME:
        return "Folder"
    ext = _extension(file_entry.get("name"))

    for cat in categories:
        if mime and mime in (cat.get("mime_types") or []):
            return cat["name"]
        if mime and any(mime.startswith(p) for p in (cat.get("mime_prefixes") or [])):
            return cat["name"]
        if ext and ext in (cat.get("extensions") or []):
            return cat["name"]
    return FALLBACK
