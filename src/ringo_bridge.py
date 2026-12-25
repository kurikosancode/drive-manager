"""Phase 3: Ringo bridge - local sorted folders -> routed Drive uploads.

Replaces ringo_organizer/drive_sync.py (which uploaded to a fixed
Ringo/<Category>/ layout under its own drive.file token). Instead:

1. The Ringo PC pipeline (organize.py, CLIP/OCR) runs unchanged as a
   subprocess - see build_organize_command() and the GUI Ringo tab.
2. Its sorted_v*/<Category>/ output is planned against routing.yaml
   ringo_categories rules (one Ringo/<Category>/ folder per category,
   type folders under Ringo/Files_by_Type/, ...).
3. Uploads go to the routed account/folder with the same safety
   pattern as transfers: verify-only dry run by default, idempotent
   skip when name+size already exists in the target folder, per-row
   JSONL log, undo trashes only files this run actually created.

Local originals are never moved or deleted by the bridge.

Usage:
    python3 -m src.ringo_bridge plan [--sorted-dir DIR]
    python3 -m src.ringo_bridge upload --plan <csv>            # verify only
    python3 -m src.ringo_bridge upload --plan <csv> --execute --confirm
    python3 -m src.ringo_bridge flow --input DIR [--execute --confirm]
"""
import argparse
import csv
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from collections import Counter
from datetime import date, datetime, timezone

from .accounts import load_registry
from .routing import (
    find_override,
    load_routing_config,
    load_routing_rules,
    resolve_target_account,
    rule_matches,
)
from .transfers import _ensure_path, _esc, _find_path

EXCLUDE_DIRS = {"_frames", "__pycache__"}


# ---------------------------------------------------------------- discovery
def default_ringo_dir(start=None):
    """Sibling ringo-organize project dir, if it looks like one."""
    start = start or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for cand in (os.path.join(start, "..", "ringo-organize"),
                 os.path.join(start, "..", "ringo_organizer"),
                 os.path.join(start, "..", "ringo-organizer")):
        cand = os.path.normpath(cand)
        if os.path.exists(os.path.join(cand, "organize.py")):
            return cand
    return os.path.normpath(os.path.join(start, "..", "ringo-organize"))


def ringo_python(ringo_dir):
    """The Ringo project's venv python if present, else this interpreter."""
    for cand in (os.path.join(ringo_dir, ".venv", "bin", "python"),
                 os.path.join(ringo_dir, ".venv", "Scripts", "python.exe"),
                 os.path.join(ringo_dir, "venv", "bin", "python"),
                 os.path.join(ringo_dir, "venv", "Scripts", "python.exe")):
        if os.path.exists(cand):
            return cand
    return sys.executable


def detect_sorted_dir(ringo_dir, explicit=None):
    if explicit:
        return explicit
    plain = os.path.join(ringo_dir, "sorted")
    if os.path.isdir(plain):
        return plain
    hits = [p for p in sorted(glob.glob(os.path.join(ringo_dir, "sorted*")))
            if os.path.isdir(p)]
    if hits:
        return max(hits, key=lambda p: (os.path.getmtime(p), p))
    return plain


def build_organize_command(ringo_dir, input_dir, output_dir,
                           backend="clip", ocr=True):
    """Subprocess command for ringo organize.py (unchanged pipeline)."""
    cmd = [ringo_python(ringo_dir), os.path.join(ringo_dir, "organize.py"),
           str(input_dir), "-o", str(output_dir),
           "--backend", backend, "--no-progress"]
    if ocr:
        cmd.append("--ocr")
    return cmd


# ------------------------------------------------------------------- scan
def scan_sorted(sorted_dir):
    """Local files under <Category>/ subfolders (recursive, flat-safe)."""
    entries = []
    root = str(sorted_dir)
    if not os.path.isdir(root):
        return entries
    for cat in sorted(os.listdir(root)):
        cat_dir = os.path.join(root, cat)
        if cat.startswith(".") or cat in EXCLUDE_DIRS or not os.path.isdir(cat_dir):
            continue
        for dirpath, dirnames, filenames in os.walk(cat_dir):
            dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
            for fn in sorted(filenames):
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, cat_dir)
                parent_rel = os.path.dirname(rel)
                entries.append({
                    "category": cat,
                    "local_path": path,
                    "file_name": fn,
                    "rel_path": rel,
                    "size_bytes": os.path.getsize(path),
                    "source_keys": [cat, parent_rel] if parent_rel else [cat],
                })
    entries.sort(key=lambda e: (e["category"], e["rel_path"]))
    return entries


def summarize_scan(entries):
    counts = Counter(e["category"] for e in entries)
    sizes = Counter()
    for e in entries:
        sizes[e["category"]] += e["size_bytes"]
    return counts, sizes


def _norm_ext(ext):
    ext = str(ext or "").strip().lower()
    if not ext:
        return ext
    return ext if ext.startswith(".") else "." + ext


def _load_upload_options(args):
    """Merge routing.yaml `upload_options:` with CLI flags (CLI wins).

    Returns dict: disabled_categories (set), skip_extensions (set),
    skip_category_extensions (dict lower-cat -> set ext), by_year,
    by_month, storage_limit_pct (float, default 90), account_limits_pct
    (dict), max_run_gb (float|None).
    """
    try:
        file_opts = load_routing_config(_rules_path(args)).get("upload_options") or {}
    except Exception:
        file_opts = {}
    disabled = {str(c) for c in (file_opts.get("disabled_categories") or [])}
    disabled.update(str(c) for c in (getattr(args, "disable_category", None) or []))
    disabled.difference_update(
        str(c) for c in (getattr(args, "enable_category", None) or []))
    skip_ext = {_norm_ext(e) for e in (file_opts.get("skip_extensions") or [])}
    skip_ext.update(_norm_ext(e) for e in (getattr(args, "skip_ext", None) or []))
    skip_cat = {}
    for cat, exts in (file_opts.get("skip_category_extensions") or {}).items():
        skip_cat[str(cat).strip().lower()] = {_norm_ext(e) for e in (exts or [])}
    for item in (getattr(args, "skip_cat_ext", None) or []):
        if ":" in item:
            cat, ext = item.split(":", 1)
            skip_cat.setdefault(cat.strip().lower(), set()).add(_norm_ext(ext))
    account_limits = {}
    for acct, pct in (file_opts.get("account_limits_pct") or {}).items():
        try:
            account_limits[str(acct)] = float(pct)
        except (TypeError, ValueError):
            pass
    for item in (getattr(args, "account_limit_pct", None) or []):
        if ":" in item:
            acct, pct = item.rsplit(":", 1)
            try:
                account_limits[acct.strip()] = float(pct)
            except ValueError:
                pass

    def _bool_opt(attr, key):
        value = getattr(args, attr, None)
        return bool(file_opts.get(key)) if value is None else bool(value)

    pct_cli = getattr(args, "storage_limit_pct", None)
    pct_file = file_opts.get("storage_limit_pct")
    storage_pct = float(pct_cli if pct_cli is not None
                        else (pct_file if pct_file is not None else 90))
    max_cli = getattr(args, "max_run_gb", None)
    max_run_gb = max_cli if max_cli is not None else file_opts.get("max_run_gb")
    prefix_cli = getattr(args, "unrouted_target_prefix", None)
    prefix = prefix_cli if prefix_cli is not None \
        else file_opts.get("unrouted_target_prefix")
    return {
        "disabled_categories": disabled,
        "skip_extensions": skip_ext,
        "skip_category_extensions": skip_cat,
        "by_year": _bool_opt("by_year", "by_year"),
        "by_month": _bool_opt("by_month", "by_month"),
        "storage_limit_pct": storage_pct,
        "account_limits_pct": account_limits,
        "max_run_gb": float(max_run_gb) if max_run_gb else None,
        "unrouted_target_prefix": str(prefix).strip("/") if prefix else None,
    }


def _human_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TiB"


def _account_quota(service):
    """(limit_bytes, usage_bytes) from Drive about, or None."""
    from .apply import _execute_with_retry

    try:
        resp = _execute_with_retry(lambda: service.about().get(
            fields="storageQuota"))
        quota = resp.get("storageQuota") or {}
        limit = int(quota.get("limit") or 0) or None
        usage = int(quota.get("usage") or 0)
        return (limit, usage) if limit else None
    except Exception:
        return None


# ------------------------------------------------------------------- plan
def build_bridge_plan(entries, rules, quotas=None, known_accounts=None, overrides=None,
                      target_account_override=None, options=None):
    """If target_account_override is set, every matched row goes to that
    one account (folder destinations still come from the matched rule)."""
    quotas = quotas or {}
    known = set(known_accounts) if known_accounts is not None else None
    opts = options or {}
    disabled_lower = {str(c).lower() for c in (opts.get("disabled_categories") or set())}
    skip_ext_global = {_norm_ext(e) for e in (opts.get("skip_extensions") or set())}
    skip_cat_lower = {str(k).lower(): {_norm_ext(x) for x in (v or set())}
                      for k, v in (opts.get("skip_category_extensions") or {}).items()}
    rows = []
    for e in entries:
        rel = e["rel_path"].replace(os.sep, "/")
        _cat = e["category"]
        _ext = os.path.splitext(e["file_name"])[1].lower()
        _skip_reason = None
        if _cat.lower() in disabled_lower:
            _skip_reason = f"category disabled in upload options: {_cat}"
        elif _ext and _ext in skip_ext_global:
            _skip_reason = f"extension skipped globally: {_ext}"
        elif _ext and _ext in skip_cat_lower.get(_cat.lower(), set()):
            _skip_reason = f"extension skipped for category {_cat}: {_ext}"
        if _skip_reason:
            rows.append({**_row_base(e), "action": "skip",
                         "target_account": "", "target_folder": "",
                         "rule_name": "", "needs_export": "false",
                         "reason": _skip_reason})
            continue
        synthetic = {
            "name": e["file_name"], "path": f"{e['category']}/{rel}",
            "ringo_category": e["category"], "category": "",
            "account_id": "", "mimeType": "",
        }
        rule = find_override(synthetic, overrides,
                             source_keys=e.get("source_keys")) or next(
                                 (r for r in rules if rule_matches(synthetic, r)), None)
        if rule is None:
            prefix = opts.get("unrouted_target_prefix")
            if prefix and e["category"] != "_Trash":
                fb_acct = target_account_override or "main"
                if known is not None and fb_acct not in known:
                    rows.append({**_row_base(e), "action": "review",
                                 "target_account": "", "target_folder": "",
                                 "rule_name": "", "needs_export": "false",
                                 "reason": f"unrouted category '{e['category']}' "
                                           f"fallback account {fb_acct} unknown"})
                else:
                    rows.append({**_row_base(e), "action": "upload",
                                 "target_account": fb_acct,
                                 "target_folder": f"{prefix}/{e['category']}",
                                 "rule_name": "unrouted-fallback",
                                 "needs_export": "false",
                                 "reason": f"no routing rule; unrouted fallback "
                                           f"-> {prefix}/{e['category']}"})
                continue
            rows.append({**_row_base(e), "action": "review",
                         "target_account": "", "target_folder": "",
                         "rule_name": "", "needs_export": "false",
                         "reason": f"no routing rule for Ringo category '{e['category']}'"})
            continue
        action = str(rule.get("action") or "copy").lower()
        if action == "shortcut":
            rows.append({**_row_base(e), "action": "review",
                         "target_account": str(rule.get("target_account") or ""),
                         "target_folder": str(rule.get("target_folder") or ""),
                         "rule_name": rule.get("name") or "", "needs_export": "false",
                         "reason": "shortcut action is not supported for local uploads"})
            continue
        target_account, why = resolve_target_account(rule, quotas)
        out_action = "upload"
        reason = f"rule '{rule.get('name') or '?'}': {why}"
        if target_account_override:
            target_account = target_account_override
            reason += f"; account forced to {target_account_override} (--target-account)"
        if target_account is None:
            out_action = "review"
            reason += f"; unresolved target ({why})"
        elif known is not None and target_account not in known:
            out_action = "review"
            reason += f"; unknown target account '{target_account}' (not in accounts.yaml)"
        parent_rel = os.path.dirname(rel)
        target_folder = str(rule.get("target_folder") or "")
        if opts.get("by_year") or opts.get("by_month"):
            day = _file_date(e["local_path"])
            segs = []
            if opts.get("by_year"):
                segs.append(str(day.year))
            if opts.get("by_month"):
                segs.append(f"{day.month:02d}")
            if segs:
                suffix = "/".join(segs)
                target_folder = (f"{target_folder}/{suffix}"
                                 if target_folder else suffix)
        if parent_rel and parent_rel != ".":
            target_folder = f"{target_folder}/{parent_rel.replace(os.sep, '/')}" \
                if target_folder else parent_rel.replace(os.sep, "/")
        rows.append({**_row_base(e), "action": out_action,
                     "target_account": target_account or "",
                     "target_folder": target_folder,
                     "rule_name": rule.get("name") or "", "needs_export": "false",
                     "reason": reason})
    rows.sort(key=lambda r: (r["target_account"], r["target_folder"], r["local_path"]))
    summary = {"by_category": Counter(r["ringo_category"] for r in rows)}
    return rows, summary


def _row_base(e):
    return {
        "ringo_category": e["category"], "file_name": e["file_name"],
        "local_path": e["local_path"], "size_bytes": e["size_bytes"],
    }


def write_bridge_plan(rows, summary, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"ringo_upload_plan_{when}.csv")
    fields = ["action", "ringo_category", "file_name", "local_path", "size_bytes",
              "target_account", "target_folder", "rule_name", "needs_export", "reason"]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    lines = [
        f"# Ringo Upload Plan (dry-run) - {when}", "",
        "> DRY RUN ONLY. Nothing uploaded. Local files are never moved/deleted.", "",
        f"- Upload rows: **{sum(1 for r in rows if r['action'] == 'upload')}**",
        f"- Review rows: {sum(1 for r in rows if r['action'] == 'review')}", "",
        "## By target", "",
    ]
    targets = Counter((r["target_account"], r["target_folder"])
                        for r in rows if r["action"] == "upload")
    for (acct, folder), n in sorted(targets.items()):
        byts = sum(r["size_bytes"] for r in rows if r["action"] == "upload"
                   and (r["target_account"], r["target_folder"]) == (acct, folder))
        lines.append(f"- `{acct}` `{folder}/`: {n} files")
    lines += ["", "Execute: python3 -m src.ringo_bridge upload --plan <csv> --execute --confirm",
              "Undo:    python3 -m src.undo --log <transfer log> --execute --confirm", ""]
    md_path = os.path.join(output_dir, f"ringo_upload_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return csv_path, md_path


# ----------------------------------------------------------------- upload
def _list_folder(service, folder_id):
    """filename -> {"size": int|None, "id": str} for direct children (paginated)."""
    from .apply import _execute_with_retry

    out = {}
    token = None
    while True:
        resp = _execute_with_retry(lambda tok=token: service.files().list(
            q=f"'{folder_id}' in parents and trashed = false",
            fields="nextPageToken,files(id,name,size)", pageToken=tok, pageSize=1000))
        for f in resp.get("files", []):
            try:
                size = int(f.get("size") or 0) or None
            except (TypeError, ValueError):
                size = None
            out[f["name"]] = {"size": size, "id": f.get("id")}
        token = resp.get("nextPageToken")
        if not token:
            return out


def _unique_remote_name(existing, name):
    if name not in existing:
        return name
    stem, ext = os.path.splitext(name)
    i = 1
    while f"{stem} ({i}){ext}" in existing:
        i += 1
    return f"{stem} ({i}){ext}"


def _file_md5(path):
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _find_by_md5(service, md5):
    from .apply import _execute_with_retry

    resp = _execute_with_retry(lambda: service.files().list(
        q=f"md5Checksum = '{md5}' and trashed = false",
        fields="files(id,name)", pageSize=5))
    files = resp.get("files", [])
    return files[0]["id"] if files else None


def _upload_local_file(service, local_path, name, parent_id):
    from googleapiclient.http import MediaFileUpload

    from .apply import _execute_with_retry

    # 8 MiB chunks (multiple of the 256 KiB minimum) instead of the
    # 256 KiB default: far fewer round trips per file, much faster
    # especially for videos and on high-latency links.
    media = MediaFileUpload(str(local_path), resumable=True,
                            chunksize=8 * 1024 * 1024)
    return _execute_with_retry(lambda: service.files().create(
        body={"name": name, "parents": [parent_id]}, media_body=media,
        fields="id,name,size"))


# ---------------------------------------------------------- compression
# Videos are transcoded just before upload (Drive-only): local originals
# stay untouched, Drive receives a smaller MP4. Results are cached under
# compressed_cache/ keyed by source stats + encode settings, so retries
# and re-runs reuse them. Any failure falls back to the original file.
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".wmv",
                    ".flv", ".m4v"}
_ENCODERS_CACHE = None


def _available_encoders():
    global _ENCODERS_CACHE
    if _ENCODERS_CACHE is not None:
        return _ENCODERS_CACHE
    found = set()
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                             capture_output=True, text=True, timeout=30).stdout
        for name in ("libx264", "h264_nvenc", "h264_vaapi"):
            if name in out:
                found.add(name)
    except Exception:
        pass
    _ENCODERS_CACHE = found
    return found


def _choose_encoder(requested, available=None):
    """auto/gpu -> NVENC, then VAAPI, then libx264; cpu -> libx264."""
    available = _available_encoders() if available is None else available
    if requested in ("auto", "gpu"):
        if "h264_nvenc" in available and shutil.which("nvidia-smi"):
            return "h264_nvenc"
        if "h264_vaapi" in available and os.path.exists("/dev/dri/renderD128"):
            return "h264_vaapi"
    return "libx264"


def build_encode_command(src, dst, encoder, crf, max_height, preset="medium"):
    """ffmpeg argv for one transcode (audio always copied untouched)."""
    filters = []
    if max_height:
        filters.append(f"scale=-2:min({max_height}\\,ih)")
    cmd = ["ffmpeg", "-y"]
    if encoder == "h264_vaapi":
        cmd += ["-vaapi_device", "/dev/dri/renderD128"]
    cmd += ["-i", str(src)]
    if encoder == "h264_nvenc":
        filters.append("format=nv12")
        cmd += ["-vf", ",".join(filters), "-c:v", "h264_nvenc",
                "-preset", "p4", "-cq", str(crf)]
    elif encoder == "h264_vaapi":
        filters += ["format=nv12", "hwupload"]
        cmd += ["-vf", ",".join(filters), "-c:v", "h264_vaapi",
                "-qp", str(crf)]
    else:
        filters.append("format=yuv420p")
        cmd += ["-vf", ",".join(filters), "-c:v", "libx264",
                "-preset", preset, "-crf", str(crf)]
    cmd += ["-c:a", "copy", "-movflags", "+faststart", str(dst)]
    return cmd


def _compress_cache_dir():
    path = Path(__file__).resolve().parent.parent / "compressed_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _should_compress(path, threshold_bytes):
    path = Path(path)
    return path.suffix.lower() in VIDEO_EXTENSIONS \
        and path.stat().st_size > threshold_bytes


def _compressed_cache_path(src, encoder, crf, max_height, preset):
    """Deterministic cache destination for a transcode (no encoding)."""
    src = Path(src)
    st = src.stat()
    key_src = (f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}|{encoder}"
               f"|{crf}|{max_height}|{preset}")
    key = hashlib.sha1(key_src.encode()).hexdigest()[:16]
    safe_stem = "".join(c if c.isalnum() or c in "-_" else "_"
                        for c in src.stem)[:60] or "video"
    return _compress_cache_dir() / f"{safe_stem}-{key}.mp4"


def _is_valid_mp4(path):
    """ffprobe sanity check for a cached encode (False if unreadable)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30)
        streams = json.loads(out.stdout or "{}").get("streams") or []
        return any(s.get("codec_type") == "video" for s in streams)
    except Exception:
        return not shutil.which("ffprobe")  # cannot verify: trust cache


def compress_video(src, encoder="auto", crf=28, max_height=720,
                   preset="medium"):
    """Transcode src into the cache; return cached MP4 path or None.

    None means "upload the original" (ffmpeg missing, encode failed, or
    the result was not smaller). Successful encodes are cached by
    (path, size, mtime, settings) so repeat runs are free.
    """
    src = Path(src)
    st = src.stat()
    dst = _compressed_cache_path(src, encoder, crf, max_height, preset)
    if dst.exists() and dst.stat().st_size > 0:
        if _is_valid_mp4(dst):
            return dst
        print(f"  cached encode invalid, re-encoding: {dst.name}", flush=True)
        try:
            dst.unlink()
        except OSError:
            pass
    chosen = _choose_encoder(encoder)
    attempts = [chosen] + (["libx264"] if chosen != "libx264" else [])
    for enc in attempts:
        tmp = dst.parent / f"{dst.stem}.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
        print(f"  compressing ({enc}, crf {crf}, "
              f"max-height {max_height or 'orig'}): {src.name}", flush=True)
        try:
            proc = subprocess.run(
                build_encode_command(src, tmp, enc, crf, max_height, preset),
                capture_output=True, text=True)
            if proc.returncode == 0 and tmp.exists() \
                    and 0 < tmp.stat().st_size < st.st_size:
                os.replace(tmp, dst)
                return dst
            tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
            print(f"  compression via {enc} failed/no-gain "
                  f"({tail[0][:200]}), trying next/fallback",
                  flush=True)
        except Exception as exc:
            print(f"  compression via {enc} error: {exc}", flush=True)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return None


NAME_PATTERNS = ("original", "date", "category-date", "sequential")

_FILENAME_DATE_RE = re.compile(r"(20\d{2})(\d{2})(\d{2})")
_FILENAME_DASH_DATE_RE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")


def _valid_date(y, m, d):
    try:
        return date(int(y), int(m), int(d))
    except ValueError:
        return None


def _file_date(src):
    """Best civil date for a file: filename pattern, then EXIF/video
    creation metadata, then filesystem mtime (today if all fails).
    Copied files (plain `cp` without -p) lose mtime but keep filenames
    and EXIF, so both outrank mtime."""
    src = Path(src)
    name = src.name
    m = _FILENAME_DATE_RE.search(name)
    if m:
        found = _valid_date(m.group(1), m.group(2), m.group(3))
        if found:
            return found
    m = _FILENAME_DASH_DATE_RE.search(name)
    if m:
        found = _valid_date(m.group(1), m.group(2), m.group(3))
        if found:
            return found
    stem = src.stem
    if re.fullmatch(r"\d{13}", stem):  # epoch milliseconds filename
        try:
            return datetime.fromtimestamp(int(stem) / 1000).date()
        except (OSError, OverflowError, ValueError):
            pass
    elif re.fullmatch(r"\d{10}", stem):  # epoch seconds filename
        try:
            return datetime.fromtimestamp(int(stem)).date()
        except (OSError, OverflowError, ValueError):
            pass
    # EXIF DateTimeOriginal (36867), then DateTime (306)
    try:
        from PIL import Image
        with Image.open(src) as im:
            exif = im.getexif()
            for tag in (36867, 306):
                raw = exif.get(tag) if exif else None
                if raw:
                    parsed = datetime.strptime(str(raw)[:19], "%Y:%m:%d %H:%M:%S")
                    return parsed.date()
    except Exception:
        pass
    # Video container creation_time via ffprobe
    if src.suffix.lower() in VIDEO_EXTENSIONS:
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries",
                 "format_tags=creation_time", "-of", "json", str(src)],
                capture_output=True, text=True, timeout=30)
            created = (json.loads(out.stdout or "{}").get("format", {})
                       .get("tags", {}).get("creation_time") or "")
            if created:
                return datetime.fromisoformat(created.replace("Z", "+00:00")).date()
        except Exception:
            pass
    try:
        return datetime.fromtimestamp(src.stat().st_mtime).date()
    except OSError:
        return date.today()


def _apply_upload_names(rows, pattern):
    """Assign row['upload_name'] per naming pattern (original = unchanged).

    Patterns: date -> YYYY-MM-DD_<name>; category-date ->
    <Category>_YYYY-MM-DD_<name>; sequential -> <Category>_NNN_<name>
    (numbered per account+folder+category in plan order). Dates come
    from _file_date (filename -> EXIF/video metadata -> mtime).
    """
    if not pattern or pattern == "original":
        return rows
    counters = {}
    for r in rows:
        src = Path(r.get("source_local_path") or r["local_path"])
        day = _file_date(src).strftime("%Y-%m-%d")
        cat = str(r.get("ringo_category") or "File").replace("/", "_")
        key = (r.get("target_account"), r.get("target_folder"), cat)
        counters[key] = counters.get(key, 0) + 1
        fname = r["file_name"]
        if pattern == "date":
            name = f"{day}_{fname}"
        elif pattern == "category-date":
            name = f"{cat}_{day}_{fname}"
        elif pattern == "sequential":
            name = f"{cat}_{counters[key]:03d}_{fname}"
        else:
            name = fname
        r["upload_name"] = name
    return rows


def verify_bridge_row(get_service, row, folder_cache=None):
    """(status, reason) for one upload row. Read-only; changes nothing.

    folder_cache: optional {(account, folder): folder_id|None} shared
    across rows so each destination folder is looked up once, not per file.
    """
    local = row.get("local_path") or ""
    if not os.path.isfile(local):
        return "missing_local", "local file not found"
    try:
        current = os.path.getsize(local)
    except OSError as exc:
        return "missing_local", str(exc)
    if str(current) != str(row.get("size_bytes") or current):
        return "stale_plan", f"local size {current} != planned {row.get('size_bytes')} (re-plan)"
    try:
        svc = get_service(row.get("target_account") or "")
    except Exception as exc:
        return "target_unavailable", f"target account lookup failed: {exc}"
    cache_key = (row.get("target_account") or "", row.get("target_folder") or "")
    if folder_cache is not None and cache_key in folder_cache:
        existing = folder_cache[cache_key]
    else:
        existing = _find_path(svc, row.get("target_folder") or "")
        if folder_cache is not None:
            folder_cache[cache_key] = existing
    return "ok", "verified; " + ("target folder exists" if existing
                                  else "target folder will be created")


def execute_bridge_upload(svc, row, emit, folder_cache=None, dedupe_by_md5=False,
                          listing_cache=None):
    """Upload one verified row to the target account. Returns True if the
    row ends completed (uploaded now, or already present).

    listing_cache: optional {parent_id: {name: {"size", "id"}}} shared
    across rows - each destination folder is listed once per run and
    updated in memory after each upload, instead of once per file.
    """
    from .apply import _safe

    folder_cache = folder_cache if folder_cache is not None else {}
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(), "kind": "ringo_upload",
        "ringo_category": row.get("ringo_category"),
        "file_name": row.get("file_name"), "local_path": row.get("local_path"),
        "source_local_path": row.get("source_local_path") or row.get("local_path"),
        "target_account": row.get("target_account"),
        "target_folder": row.get("target_folder"),
        "target_parent_id": None, "dst_file_id": None,
        "created_by_run": False, "size_bytes": row.get("size_bytes"),
        "status": "pending",
    }
    emit(dict(entry))
    try:
        parent_id = _ensure_path(svc, row.get("target_folder") or "", folder_cache)
        entry["target_parent_id"] = parent_id
        local_path, name = row.get("local_path"), row.get("file_name") or ""
        if dedupe_by_md5:
            existing_id = _find_by_md5(svc, _file_md5(local_path))
            if existing_id:
                entry.update(dst_file_id=existing_id, created_by_run=False,
                             deduped_by_md5=True)
                print(f"  skipped (same md5 on Drive): {_safe(row.get('local_path'))}", flush=True)
                entry["status"] = "completed"
                emit({**entry, "event": "complete"})
                return True
        if listing_cache is not None and parent_id in listing_cache:
            existing = listing_cache[parent_id]
        else:
            existing = _list_folder(svc, parent_id)
            if listing_cache is not None:
                listing_cache[parent_id] = existing
        local_size = os.path.getsize(local_path)
        expected_name = row.get("upload_name") or name
        if expected_name in existing and (existing[expected_name].get("size") is None
                                          or existing[expected_name].get("size") == local_size):
            entry.update(dst_file_id=existing[expected_name].get("id"),
                         created_by_run=False, skipped_existing=True)
            entry["status"] = "completed"
            print(f"  skipped (already on Drive): {_safe(local_path)}", flush=True)
            emit({**entry, "event": "complete"})
            return True
        upload_name = (expected_name if expected_name not in existing
                       else _unique_remote_name(existing, expected_name))
        created = _upload_local_file(svc, local_path, upload_name, parent_id)
        entry["dst_file_id"] = created.get("id")
        existing[upload_name] = {"size": local_size, "id": created.get("id")}
        entry["created_by_run"] = True
        entry["uploaded_name"] = upload_name
        entry["status"] = "completed"
        print(f"  uploaded: {_safe(local_path)} -> [{row.get('target_account')}] "
              f"{_safe(row.get('target_folder'))}/{_safe(upload_name)}", flush=True)
    except Exception as exc:  # noqa: BLE001 - per-row failure, keep going
        from .apply import _safe
        entry["status"] = f"failed: {_safe(exc)}"
        print(f"  FAILED: {_safe(row.get('local_path'))}: {_safe(exc)}", flush=True)
    emit({**entry, "event": "complete"})
    return entry["status"] == "completed"


def _find_folder_anywhere(service, name, parent_id=None):
    """Folder by name regardless of its parent (root preferred).

    Transfers' root-anchored lookup misses folders the user has nested
    by hand (e.g. Ringo/ moved under another folder); for bridge
    targets the segment names are specific enough to match anywhere.
    """
    from .apply import _execute_with_retry, _is_at_root, _resolve_root_id

    q = (f"name = '{_esc(name)}' and mimeType = 'application/vnd.google-apps.folder' "
         f"and trashed = false")
    if parent_id:
        q += f" and '{parent_id}' in parents"
    resp = _execute_with_retry(lambda: service.files().list(
        q=q, spaces="drive", corpora="user", supportsAllDrives=False,
        includeItemsFromAllDrives=False, fields="files(id,name,parents)",
        pageSize=20))
    files = resp.get("files", [])
    if not files:
        return None
    if parent_id:
        return files[0]["id"]
    try:
        root_id = _resolve_root_id(service)
    except Exception:
        root_id = None
    for f in files:
        if _is_at_root(f.get("parents") or [], root_id):
            return f["id"]
    return files[0]["id"]


def _find_path_ids_anywhere(service, path):
    """Existing folder ids per segment of a slash path, or None."""
    parent = None
    ids = []
    for seg in [s for s in str(path or "").split("/") if s.strip()]:
        parent = _find_folder_anywhere(service, seg.strip(), parent)
        if not parent:
            return None
        ids.append(parent)
    return ids or None


def _find_path_anywhere(service, path):
    ids = _find_path_ids_anywhere(service, path)
    return ids[-1] if ids else None


# -------------------------------------------------------------------- CLI
def _load_accounts(args):
    cfg = {"accounts_path": "accounts.yaml"}
    if args.config and os.path.exists(args.config):
        import yaml
        with open(args.config, encoding="utf-8") as f:
            cfg.update(yaml.safe_load(f) or {})
    accounts_path = getattr(args, "accounts", None) or cfg.get("accounts_path") or "accounts.yaml"
    return load_registry(accounts_path=accounts_path, config_path=args.config), accounts_path


def _rules_path(args):
    if getattr(args, "rules", None):
        return args.rules
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "routing.yaml")


def _plan_cmd(args, ringo_dir, sorted_dir):
    rules = load_routing_rules(_rules_path(args))
    entries = scan_sorted(sorted_dir)
    if not entries:
        print(f"No category files found under {sorted_dir}")
        return 2, None
    registry, _ = _load_accounts(args)
    target_override = getattr(args, "target_account", None) or None
    if target_override and target_override not in registry:
        print(f"Unknown target account '{target_override}'. Known: {', '.join(registry) or '(none)'}")
        return 2, None
    quotas = {}
    if not getattr(args, "no_live_quota", False):
        from .routing import fetch_quotas
        _reg, accounts_path = _load_accounts(args)
        quotas = fetch_quotas(list(registry), accounts_path, args.config)
    overrides = load_routing_config(_rules_path(args)).get("overrides")
    rows, summary = build_bridge_plan(entries, rules, quotas=quotas,
                                      known_accounts=set(registry), overrides=overrides,
                                      target_account_override=target_override,
                                      options=_load_upload_options(args))
    csv_path, md_path = write_bridge_plan(rows, summary, args.output_dir)
    counts, _sizes = summarize_scan(entries)
    print("Categories: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    print(f"Upload rows: {sum(1 for r in rows if r['action'] == 'upload')}, "
          f"review: {sum(1 for r in rows if r['action'] == 'review')}, "
          f"skip: {sum(1 for r in rows if r['action'] == 'skip')}")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0, csv_path


def _upload_cmd(args):
    from .auth import FULL_SCOPE, READONLY_SCOPE, MissingCredentialsError, get_service_for_account

    if args.execute and not args.confirm:
        print("Refusing to execute: pass BOTH --execute and --confirm.")
        return 2
    if not args.plan or not os.path.exists(args.plan):
        print("No upload plan CSV found. Run the plan step first.")
        return 2
    with open(args.plan, newline="", encoding="utf-8") as f:
        all_rows = list(csv.DictReader(f))
    rows = [r for r in all_rows if (r.get("action") or "").strip() == "upload"]
    print(f"Plan: {args.plan}\nRows: {len(rows)} upload "
          f"({len(all_rows) - len(rows)} review/skipped)\n")

    registry, accounts_path = _load_accounts(args)
    for r in rows:
        acct = r.get("target_account") or ""
        if acct not in registry:
            print(f"Unknown target account '{acct}' in plan (not in accounts.yaml).")
            return 2

    cache = {}

    def get_service(account, full):
        key = (account, full)
        if key not in cache:
            scopes = [FULL_SCOPE] if full else [READONLY_SCOPE]
            cache[key] = get_service_for_account(
                account, scopes=scopes, accounts_path=accounts_path,
                config_path=args.config)
        return cache[key]

    try:
        for acct in sorted({r["target_account"] for r in rows}):
            get_service(acct, bool(args.execute))
    except MissingCredentialsError as exc:
        print(str(exc))
        return 2

    print("Verifying rows against local files + live Drive...")
    results = []
    verify_folder_cache = {}
    for i, r in enumerate(rows, 1):
        status, reason = verify_bridge_row(
            lambda a: get_service(a, bool(args.execute)), r,
            folder_cache=verify_folder_cache)
        results.append({**r, "verify_status": status, "reason": reason})
        if i % 100 == 0 or i == len(rows):
            print(f"  verified {i}/{len(rows)}...", flush=True)
    from collections import Counter
    print("Verification:", dict(Counter(r["verify_status"] for r in results)))

    os.makedirs(args.log_dir, exist_ok=True)
    verify_log = os.path.join(
        args.log_dir, f"verify_ringo_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
    with open(verify_log, "w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r) + "\n")

    targets = [r for r in results if r["verify_status"] == "ok"]
    if args.limit is not None:
        targets = targets[:args.limit]
    if not args.execute:
        print(f"\nDry-run only - nothing uploaded. Verification log: {verify_log}")
        return 0

    _apply_upload_names(targets, getattr(args, "name_pattern", "original"))

    # Drive-only video compression: transcode large videos into the cache
    # (originals untouched) and upload those instead. Encodes run in a
    # worker pool (--compress-workers; GPU NVENC/CPU x264 both parallelize
    # across files, cache makes repeats free).
    if getattr(args, "compress", True):
        threshold = int(float(getattr(args, "min_size_mb", 10) or 0)
                        * 1024 * 1024)
        candidates = []
        for r in targets:
            try:
                if _should_compress(Path(r["local_path"]), threshold):
                    candidates.append(r)
            except OSError:
                pass
        # Sweep orphan temp files from killed/interrupted encodes.
        for _tmp in _compress_cache_dir().glob("*.tmp.mp4"):
            try:
                _tmp.unlink(missing_ok=True)
            except OSError:
                pass
        if candidates:
            from concurrent.futures import ThreadPoolExecutor, as_completed

            c_workers = max(1, int(getattr(args, "compress_workers", 2) or 1))
            print(f"Compressing {len(candidates)} video(s) with "
                  f"{c_workers} worker(s)...", flush=True)

            def _cjob(row):
                return compress_video(
                    Path(row["local_path"]),
                    encoder=getattr(args, "encoder", "auto"),
                    crf=int(getattr(args, "crf", 28)),
                    max_height=int(getattr(args, "max_height", 720)),
                    preset=getattr(args, "preset", "medium"))

            done_c = 0
            with ThreadPoolExecutor(max_workers=c_workers) as pool:
                futures = {pool.submit(_cjob, r): r for r in candidates}
                for fut in as_completed(futures):
                    done_c += 1
                    r = futures[fut]
                    print(f"progress {done_c}/{len(candidates)} compressing",
                          flush=True)
                    try:
                        dst = fut.result()
                    except Exception as exc:
                        print(f"  compression failed for {r['file_name']}: "
                              f"{str(exc)[:200]}", flush=True)
                        dst = None
                    if dst is not None:
                        src = Path(r["local_path"])
                        r["source_local_path"] = str(src)
                        r["compressed_path"] = str(dst)
                        r["local_path"] = str(dst)
                        r["size_bytes"] = dst.stat().st_size
                        print(f"  compressed {src.name}: "
                              f"{src.stat().st_size // 1024} KiB"
                              f" -> {dst.stat().st_size // 1024} KiB", flush=True)

    # Storage notice + guard: exact post-compression sizes per account,
    # checked against per-account limits (routing upload_options or CLI).
    _opts = _load_upload_options(args)
    _per_acct_bytes = {}
    _per_acct_files = Counter()
    for r in targets:
        _acct = r.get("target_account") or ""
        try:
            _sz = int(r.get("size_bytes") or Path(r["local_path"]).stat().st_size)
        except (OSError, TypeError, ValueError):
            _sz = 0
        _per_acct_bytes[_acct] = _per_acct_bytes.get(_acct, 0) + _sz
        _per_acct_files[_acct] += 1
    _total_bytes = sum(_per_acct_bytes.values())
    print(f"STORAGE_NOTICE total={_human_bytes(_total_bytes)} "
          f"files={len(targets)}", flush=True)
    for _acct in sorted(_per_acct_bytes):
        print(f"STORAGE_NOTICE {_acct}: {_human_bytes(_per_acct_bytes[_acct])} "
              f"({ _per_acct_files[_acct]} files)", flush=True)
    if _opts.get("max_run_gb") and _total_bytes > _opts["max_run_gb"] * 1024 ** 3:
        print(f"STORAGE_LIMIT_EXCEEDED total {_human_bytes(_total_bytes)} "
              f"> --max-run-gb {_opts['max_run_gb']}; refusing to upload",
              flush=True)
        return 2
    _violations = []
    for _acct in sorted(_per_acct_bytes):
        _pct_limit = (_opts.get("account_limits_pct") or {}).get(
            _acct, _opts.get("storage_limit_pct") or 90)
        if not _pct_limit:
            continue
        _quota = _account_quota(get_service(_acct, True))
        if not _quota:
            print(f"  quota unknown for {_acct} (skipping limit check)",
                  flush=True)
            continue
        _limit_b, _usage_b = _quota
        _pct = ((_usage_b + _per_acct_bytes[_acct]) / _limit_b * 100) if _limit_b else 0
        print(f"  quota {_acct}: usage {_human_bytes(_usage_b)} + run "
              f"{_human_bytes(_per_acct_bytes[_acct])} = {_pct:.1f}% "
              f"of {_human_bytes(_limit_b)} (limit {_pct_limit}%)", flush=True)
        if _pct > _pct_limit:
            _violations.append(_acct)
    if _violations:
        print(f"STORAGE_LIMIT_EXCEEDED accounts over limit: "
              f"{', '.join(_violations)}; refusing to upload", flush=True)
        return 2

    log_path = os.path.join(
        args.log_dir, f"ringo_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
    executed = failed = 0
    folder_cache = {}
    listing_cache = {}
    workers = max(1, int(getattr(args, "workers", 4) or 1))

    # Pre-resolve every destination folder + listing serially, so worker
    # threads only do cache reads (googleapiclient services are created
    # per thread below; a shared service/Http is not thread-safe).
    # Existing folders (incl. shared-with-me targets) get a permission
    # preflight: a Viewer-only folder aborts the run before any upload.
    from .apply import _execute_with_retry as _retry_preflight
    _blocked_targets = []
    for acct, folder in sorted({(r["target_account"], r["target_folder"] or "")
                                for r in targets}):
        svc0 = get_service(acct, True)
        # If the target folder already exists nested anywhere (e.g. the
        # user moved Ringo/ under another folder), seed the cache with
        # its ids so uploads land there instead of creating a duplicate.
        existing_ids = _find_path_ids_anywhere(svc0, folder)
        if existing_ids:
            walked = []
            for seg, fid in zip([s for s in str(folder).split("/") if s.strip()],
                                existing_ids):
                walked.append(seg.strip())
                folder_cache["/".join(walked)] = fid
            pid = existing_ids[-1]
        else:
            pid = _ensure_path(svc0, folder, folder_cache)
        if pid:
            try:
                _caps = (_retry_preflight(lambda p=pid: svc0.files().get(
                    fileId=p, fields="capabilities(canEdit,canAddChildren)"))
                    or {}).get("capabilities") or {}
                _can_write = _caps.get("canEdit")
                if _can_write is None:
                    _can_write = _caps.get("canAddChildren")
                print(f"TARGET_FOLDER {acct} {folder}: canEdit={_can_write}",
                      flush=True)
                if _can_write is False:
                    _blocked_targets.append(f"{acct}:{folder}")
            except Exception as _exc:
                print(f"  TARGET_FOLDER {acct} {folder}: permission check "
                      f"failed ({str(_exc)[:200]}), continuing", flush=True)
        if pid and pid not in listing_cache:
            listing_cache[pid] = _list_folder(svc0, pid)
    if _blocked_targets:
        print("TARGET_BLOCKED no write permission on: "
              + ", ".join(_blocked_targets)
              + "; refusing to upload (Editor access required)", flush=True)
        return 2

    import threading
    from concurrent.futures import ThreadPoolExecutor, as_completed

    thread_local = threading.local()

    def thread_service(account):
        services = getattr(thread_local, "services", None)
        if services is None:
            services = thread_local.services = {}
        if account not in services:
            services[account] = get_service_for_account(
                account, scopes=[FULL_SCOPE], accounts_path=accounts_path,
                config_path=args.config)
        return services[account]

    emit_lock = threading.Lock()
    with open(log_path, "a", encoding="utf-8") as log:
        def emit(entry):
            with emit_lock:
                log.write(json.dumps(entry) + "\n")
                log.flush()

        def _job(row):
            return execute_bridge_upload(
                thread_service(row["target_account"]), row, emit, folder_cache,
                dedupe_by_md5=bool(args.dedupe_by_md5),
                listing_cache=listing_cache)

        print(f"Uploading {len(targets)} files with {workers} worker(s)...", flush=True)
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_job, r): r for r in targets}
            successful_ids = set()
            for fut in as_completed(futures):
                done += 1
                try:
                    ok = fut.result()
                except Exception as exc:  # per-row failures are already
                    ok = False              # reported by execute_bridge_upload
                    print(f"  FAILED (worker): {str(exc)[:300]}", flush=True)
                if ok:
                    executed += 1
                    successful_ids.add(id(futures[fut]))
                else:
                    failed += 1
                # Machine-readable line for GUI progress bars (Ringo parses
                # this); human summary every 100 files.
                print(f"UPLOAD_PROGRESS {done}/{len(targets)}", flush=True)
                if done % 100 == 0 or done == len(targets):
                    print(f"  progress {done}/{len(targets)} "
                          f"(uploaded/completed {executed}, failed {failed})", flush=True)
    # Delete compressed-cache entries whose upload completed (failed
    # rows keep theirs for retry). Only files inside the cache dir.
    _cache_resolved = _compress_cache_dir().resolve()
    _deleted = 0
    for r in targets:
        if id(r) not in successful_ids or not r.get("compressed_path"):
            continue
        _cached = Path(r["compressed_path"])
        try:
            if _cached.resolve().parent == _cache_resolved and _cached.exists():
                _cached.unlink()
                _deleted += 1
        except OSError:
            pass
    if _deleted:
        print(f"Deleted {_deleted} compressed cache file(s) after successful upload")
    print(f"\nUploaded/completed: {executed}  Failed: {failed}")
    print(f"Log: {log_path}")
    print(f"Undo: python3 -m src.undo --log {log_path} --execute --confirm")
    return 0 if failed == 0 else 1


def _check_cmd(args, ringo_dir, sorted_dir):
    """Read-only integrity: local sorted files vs Drive destination folders.

    Builds the same plan an upload would use (routing + naming pattern),
    then for each (account, target folder) lists Drive and reports
    expected/present/missing/size-mismatch/extra-remote counts.
    Exit 0 = clean, 1 = discrepancies found, 2 = could not run.
    """
    from .auth import FULL_SCOPE, MissingCredentialsError, get_service_for_account

    rules = load_routing_rules(_rules_path(args))
    entries = scan_sorted(sorted_dir)
    if not entries:
        print(f"No category files found under {sorted_dir}")
        return 2
    registry, accounts_path = _load_accounts(args)
    target_override = getattr(args, "target_account", None) or None
    if target_override and target_override not in registry:
        print(f"Unknown target account '{target_override}'. Known: {', '.join(registry) or '(none)'}")
        return 2
    overrides = load_routing_config(_rules_path(args)).get("overrides")
    rows, _summary = build_bridge_plan(
        entries, rules, quotas={}, known_accounts=set(registry),
        overrides=overrides, target_account_override=target_override,
        options=_load_upload_options(args))
    rows = [r for r in rows if (r.get("action") or "").strip() == "upload"]
    _apply_upload_names(rows, getattr(args, "name_pattern", "original"))

    compress_on = getattr(args, "compress", True)
    threshold = int(float(getattr(args, "min_size_mb", 10) or 0) * 1024 * 1024)
    expected = {}
    for r in rows:
        name = r.get("upload_name") or r["file_name"]
        try:
            size = int(r.get("size_bytes") or 0) or None
        except (TypeError, ValueError):
            size = None
        src = Path(r["local_path"])
        if compress_on:
            try:
                if _should_compress(src, threshold):
                    cached = _compressed_cache_path(
                        src, getattr(args, "encoder", "auto"),
                        int(getattr(args, "crf", 28)),
                        int(getattr(args, "max_height", 720)),
                        getattr(args, "preset", "medium"))
                    size = cached.stat().st_size if cached.exists() else None
            except OSError:
                size = None
        key = (r.get("target_account") or "", r.get("target_folder") or "")
        expected.setdefault(key, {})[name] = size

    totals = {"expected": 0, "present": 0, "missing": 0,
              "mismatch": 0, "extra_remote": 0}
    for (acct, folder), exp in sorted(expected.items()):
        try:
            svc = get_service_for_account(
                acct, scopes=[FULL_SCOPE], accounts_path=accounts_path,
                config_path=args.config)
        except MissingCredentialsError as exc:
            print(str(exc))
            return 2
        try:
            parent = _find_path_anywhere(svc, folder) if folder else None
            listing = _list_folder(svc, parent) if parent else {}
        except Exception as exc:
            print(f"INTEGRITY_ERROR {acct} {folder}: check failed: {exc}",
                  flush=True)
            return 2
        present = missing = mismatch = 0
        for name, size in exp.items():
            if name not in listing:
                missing += 1
            else:
                present += 1
                remote_size = listing[name].get("size")
                if size is not None and remote_size is not None \
                        and remote_size != size:
                    mismatch += 1
        extra = sum(1 for n in listing if n not in exp) if parent else 0
        totals["expected"] += len(exp)
        totals["present"] += present
        totals["missing"] += missing
        totals["mismatch"] += mismatch
        totals["extra_remote"] += extra
        print(f"INTEGRITY {acct} {folder}: expected={len(exp)} present={present} "
              f"missing={missing} mismatch={mismatch} extra_remote={extra}",
              flush=True)
    print("INTEGRITY_TOTAL expected={expected} present={present} "
          "missing={missing} mismatch={mismatch} "
          "extra_remote={extra_remote}".format(**totals), flush=True)
    return 0 if totals["missing"] == 0 and totals["mismatch"] == 0 else 1


def _rename_cmd(args, ringo_dir, sorted_dir):
    """Rename already-uploaded Drive files to the naming pattern.

    Metadata-only (files.update name): no re-upload, no quota change.
    Matches planned rows to remote files by current filename in each
    target folder; already-patterned files are skipped. Every rename
    is written to logs/rename_ringo_<ts>.jsonl (old -> new) so the
    pass is reversible. Exit 0 = clean, 1 = missing/errors, 2 = failed.
    """
    from .apply import _execute_with_retry
    from .auth import FULL_SCOPE, MissingCredentialsError, get_service_for_account

    rules = load_routing_rules(_rules_path(args))
    entries = scan_sorted(sorted_dir)
    if not entries:
        print(f"No category files found under {sorted_dir}")
        return 2
    registry, accounts_path = _load_accounts(args)
    target_override = getattr(args, "target_account", None) or None
    if target_override and target_override not in registry:
        print(f"Unknown target account '{target_override}'. Known: {', '.join(registry) or '(none)'}")
        return 2
    overrides = load_routing_config(_rules_path(args)).get("overrides")
    opts = _load_upload_options(args)
    # Plan without year/month layout: rename computes desired folders
    # itself so it can also *move* files into year/month subfolders.
    plan_opts = {**opts, "by_year": False, "by_month": False}
    rows, _summary = build_bridge_plan(
        entries, rules, quotas={}, known_accounts=set(registry),
        overrides=overrides, target_account_override=target_override,
        options=plan_opts)
    rows = [r for r in rows if (r.get("action") or "").strip() == "upload"]
    _apply_upload_names(rows, getattr(args, "name_pattern", "category-date"))

    def _desired_folder(r):
        base = r.get("target_folder") or ""
        if not (opts.get("by_year") or opts.get("by_month")):
            return base
        day = _file_date(r["local_path"])
        segs = []
        if opts.get("by_year"):
            segs.append(str(day.year))
        if opts.get("by_month"):
            segs.append(f"{day.month:02d}")
        suffix = "/".join(segs)
        return f"{base}/{suffix}" if base else suffix

    jobs = []
    already = missing = 0
    svc_by_acct = {}
    folder_cache = {}
    resolved = {}
    listings = {}

    def _svc_main(acct):
        if acct not in svc_by_acct:
            svc_by_acct[acct] = get_service_for_account(
                acct, scopes=[FULL_SCOPE], accounts_path=accounts_path,
                config_path=args.config)
        return svc_by_acct[acct]

    def _resolve(acct, folder, create=False):
        key = (acct, folder)
        if key in resolved:
            return resolved[key]
        svc = _svc_main(acct)
        ids = _find_path_ids_anywhere(svc, folder) if folder else None
        if ids:
            walked = []
            for seg, fid in zip([s for s in str(folder).split("/") if s.strip()], ids):
                walked.append(seg.strip())
                folder_cache["/".join(walked)] = fid
            pid = ids[-1]
        elif create and folder:
            pid = _ensure_path(svc, folder, folder_cache)
        else:
            pid = None
        resolved[key] = pid
        return pid

    def _listing(acct, folder, create=False):
        key = (acct, folder)
        if key not in listings:
            pid = _resolve(acct, folder, create=create)
            listings[key] = dict(_list_folder(_svc_main(acct), pid)) if pid else {}
        return listings[key]

    try:
        for r in rows:
            acct = r.get("target_account") or ""
            current_folder = r.get("target_folder") or ""
            desired_folder = _desired_folder(r)
            desired = r.get("upload_name") or r["file_name"]
            original = r["file_name"]
            cur_listing = _listing(acct, current_folder)
            des_listing = cur_listing if desired_folder == current_folder \
                else _listing(acct, desired_folder)
            if desired in des_listing:
                already += 1
            elif original in cur_listing:
                new_pid = _resolve(acct, desired_folder, create=True) \
                    if desired_folder != current_folder else resolved.get((acct, current_folder))
                job = {
                    "file_id": cur_listing[original].get("id"),
                    "old_name": original, "new_name": desired,
                    "account": acct, "folder": current_folder,
                    "new_folder": desired_folder,
                    "old_parent_id": resolved.get((acct, current_folder)),
                    "new_parent_id": new_pid,
                    "category": r.get("ringo_category"),
                }
                jobs.append(job)
                des_listing[desired] = cur_listing.pop(original)
            else:
                missing += 1
    except MissingCredentialsError as exc:
        print(str(exc))
        return 2
    print(f"Renaming {len(jobs)} file(s) ({already} already patterned, "
          f"{missing} missing on Drive)...", flush=True)
    if not jobs:
        print("RENAME_TOTAL renamed=0 already_new={} missing={} errors=0"
              .format(already, missing))
        return 0 if missing == 0 else 1

    import threading
    from concurrent.futures import ThreadPoolExecutor, as_completed

    workers = max(1, int(getattr(args, "workers", 4) or 1))
    thread_local = threading.local()

    def thread_service(account):
        services = getattr(thread_local, "services", None)
        if services is None:
            services = thread_local.services = {}
        if account not in services:
            services[account] = get_service_for_account(
                account, scopes=[FULL_SCOPE], accounts_path=accounts_path,
                config_path=args.config)
        return services[account]

    def _job(job):
        svc = thread_service(job["account"])
        extra = {}
        if job.get("new_parent_id") and job.get("new_parent_id") != job.get("old_parent_id"):
            extra["addParents"] = job["new_parent_id"]
            if job.get("old_parent_id"):
                extra["removeParents"] = job["old_parent_id"]
        _execute_with_retry(lambda: svc.files().update(
            fileId=job["file_id"], body={"name": job["new_name"]}, **extra))
        return job

    renamed = errors = 0
    log_entries = []
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_job, j) for j in jobs]
        for fut in as_completed(futures):
            done += 1
            try:
                job = fut.result()
                renamed += 1
                log_entries.append({**job, "event": "renamed",
                                    "ts": datetime.now(timezone.utc).isoformat()})
            except Exception as exc:
                errors += 1
                print(f"  FAILED rename: {str(exc)[:300]}", flush=True)
            print(f"progress {done}/{len(jobs)} renaming", flush=True)
    os.makedirs(getattr(args, "log_dir", "logs") or "logs", exist_ok=True)
    log_path = os.path.join(
        getattr(args, "log_dir", "logs") or "logs",
        f"rename_ringo_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
    with open(log_path, "w", encoding="utf-8") as fh:
        for entry in log_entries:
            fh.write(json.dumps(entry) + "\n")
    print(f"RENAME_TOTAL renamed={renamed} already_new={already} "
          f"missing={missing} errors={errors}")
    print(f"Log: {log_path}")
    return 0 if errors == 0 and missing == 0 else 1


def _add_upload_option_args(parser):
    """Shared upload-filter/layout/limit flags (CLI overrides routing.yaml)."""
    parser.add_argument("--enable-category", action="append",
                        dest="enable_category",
                        help="Re-enable a category disabled in routing.yaml (repeatable)")
    parser.add_argument("--disable-category", action="append",
                        dest="disable_category",
                        help="Skip a category entirely (repeatable)")
    parser.add_argument("--skip-ext", action="append", dest="skip_ext",
                        help="Skip files with this extension everywhere, e.g. .mp4 (repeatable)")
    parser.add_argument("--skip-cat-ext", action="append", dest="skip_cat_ext",
                        help="Skip extension within one category: 'Anime:.mp4' (repeatable)")
    parser.add_argument("--by-year", action=argparse.BooleanOptionalAction,
                        default=None, help="Add a YYYY folder level under each category")
    parser.add_argument("--by-month", action=argparse.BooleanOptionalAction,
                        default=None, help="Add a YYYY/MM folder level under each category")
    parser.add_argument("--storage-limit-pct", type=float, default=None,
                        help="Block upload if projected quota usage exceeds this %% (default 90)")
    parser.add_argument("--account-limit-pct", action="append",
                        dest="account_limit_pct",
                        help="Per-account limit: 'Kurikooo:85' (repeatable)")
    parser.add_argument("--max-run-gb", type=float, default=None,
                        help="Block upload if this run exceeds N GiB (compressed sizes)")
    parser.add_argument("--unrouted-target-prefix", default=None,
                        help="Upload unrouted categories to <prefix>/<Category> instead of review (e.g. Share)")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Ringo bridge: sorted folders -> routed Drive uploads")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Build an upload plan from a sorted folder")
    _add_upload_option_args(p_plan)
    p_plan.add_argument("--sorted-dir")
    p_plan.add_argument("--ringo-dir")
    p_plan.add_argument("--target-account",
                        help="Force every matched row to this one account")
    p_plan.add_argument("--output-dir", default="reports")
    p_plan.add_argument("--rules")
    p_plan.add_argument("--config", default="config.yaml")
    p_plan.add_argument("--accounts")
    p_plan.add_argument("--no-live-quota", action="store_true")

    p_up = sub.add_parser("upload", help="Verify or execute an upload plan")
    _add_upload_option_args(p_up)
    p_up.add_argument("--plan", required=True)
    p_up.add_argument("--log-dir", default="logs")
    p_up.add_argument("--config", default="config.yaml")
    p_up.add_argument("--accounts")
    p_up.add_argument("--execute", action="store_true")
    p_up.add_argument("--confirm", action="store_true")
    p_up.add_argument("--limit", type=int)
    p_up.add_argument("--dedupe-by-md5", action="store_true",
                      help="Skip files whose md5 already exists anywhere on the target account")
    p_up.add_argument("--workers", type=int, default=4,
                      help="Parallel uploads (default 4; each worker uses its own Drive service)")
    p_up.add_argument("--compress", action=argparse.BooleanOptionalAction,
                      default=True,
                      help="Transcode large videos before upload (Drive-only; default on)")
    p_up.add_argument("--crf", type=int, default=28,
                      help="Video quality (lower=better/bigger; default 28=smallest)")
    p_up.add_argument("--max-height", type=int, default=720,
                      help="Downscale videos taller than this (0=keep; default 720)")
    p_up.add_argument("--encoder", choices=["auto", "gpu", "cpu"],
                      default="auto",
                      help="auto=NVENC>VAAPI>x264, gpu=hardware preferred, cpu=libx264")
    p_up.add_argument("--preset", default="medium",
                      choices=["veryfast", "fast", "medium", "slow"],
                      help="libx264 preset (default medium)")
    p_up.add_argument("--min-size-mb", type=float, default=10,
                      help="Only compress videos larger than this (default 10 MB)")
    p_up.add_argument("--name-pattern", choices=list(NAME_PATTERNS),
                      default="category-date",
                      help="Uploaded filename pattern (default category-date)")
    p_up.add_argument("--compress-workers", type=int, default=2,
                      help="Parallel video encodes (default 2)")

    p_check = sub.add_parser("check", help="Read-only local-vs-Drive integrity report")
    _add_upload_option_args(p_check)
    p_check.add_argument("--sorted-dir")
    p_check.add_argument("--ringo-dir")
    p_check.add_argument("--target-account")
    p_check.add_argument("--rules")
    p_check.add_argument("--config", default="config.yaml")
    p_check.add_argument("--accounts")
    p_check.add_argument("--name-pattern", choices=list(NAME_PATTERNS),
                         default="category-date")
    p_check.add_argument("--compress", action=argparse.BooleanOptionalAction,
                         default=True)
    p_check.add_argument("--crf", type=int, default=28)
    p_check.add_argument("--max-height", type=int, default=720)
    p_check.add_argument("--encoder", choices=["auto", "gpu", "cpu"],
                         default="auto")
    p_check.add_argument("--preset", default="medium",
                         choices=["veryfast", "fast", "medium", "slow"])
    p_check.add_argument("--min-size-mb", type=float, default=10)

    p_rename = sub.add_parser("rename", help="Rename already-uploaded Drive files to the naming pattern (metadata only)")
    _add_upload_option_args(p_rename)
    p_rename.add_argument("--sorted-dir")
    p_rename.add_argument("--ringo-dir")
    p_rename.add_argument("--target-account")
    p_rename.add_argument("--rules")
    p_rename.add_argument("--config", default="config.yaml")
    p_rename.add_argument("--accounts")
    p_rename.add_argument("--log-dir", default="logs")
    p_rename.add_argument("--workers", type=int, default=4)
    p_rename.add_argument("--name-pattern", choices=list(NAME_PATTERNS),
                          default="category-date")

    p_flow = sub.add_parser("flow", help="Run Ringo organize, then plan (and optionally upload)")
    _add_upload_option_args(p_flow)
    p_flow.add_argument("--input", required=True, help="Screenshots input folder")
    p_flow.add_argument("--ringo-dir")
    p_flow.add_argument("--sorted-dir")
    p_flow.add_argument("--backend", default="clip", choices=["clip", "mock"])
    p_flow.add_argument("--no-ocr", action="store_true")
    p_flow.add_argument("--output-dir", default="reports")
    p_flow.add_argument("--target-account",
                        help="Force every matched row to this one account")
    p_flow.add_argument("--rules")
    p_flow.add_argument("--config", default="config.yaml")
    p_flow.add_argument("--accounts")
    p_flow.add_argument("--no-live-quota", action="store_true")
    p_flow.add_argument("--execute", action="store_true")
    p_flow.add_argument("--confirm", action="store_true")
    p_flow.add_argument("--dedupe-by-md5", action="store_true")
    p_flow.add_argument("--workers", type=int, default=4,
                        help="Parallel uploads (default 4)")
    p_flow.add_argument("--compress", action=argparse.BooleanOptionalAction,
                        default=True)
    p_flow.add_argument("--crf", type=int, default=28)
    p_flow.add_argument("--max-height", type=int, default=720)
    p_flow.add_argument("--encoder", choices=["auto", "gpu", "cpu"],
                        default="auto")
    p_flow.add_argument("--preset", default="medium",
                        choices=["veryfast", "fast", "medium", "slow"])
    p_flow.add_argument("--min-size-mb", type=float, default=10)
    p_flow.add_argument("--name-pattern", choices=list(NAME_PATTERNS),
                        default="category-date")
    p_flow.add_argument("--compress-workers", type=int, default=2)

    args = parser.parse_args(argv)

    if args.cmd == "plan":
        ringo_dir = args.ringo_dir or default_ringo_dir()
        sorted_dir = detect_sorted_dir(ringo_dir, args.sorted_dir)
        code, _csv = _plan_cmd(args, ringo_dir, sorted_dir)
        return code

    if args.cmd == "upload":
        return _upload_cmd(args)

    if args.cmd == "check":
        ringo_dir = args.ringo_dir or default_ringo_dir()
        sorted_dir = detect_sorted_dir(ringo_dir, args.sorted_dir)
        return _check_cmd(args, ringo_dir, sorted_dir)

    if args.cmd == "rename":
        ringo_dir = args.ringo_dir or default_ringo_dir()
        sorted_dir = detect_sorted_dir(ringo_dir, args.sorted_dir)
        return _rename_cmd(args, ringo_dir, sorted_dir)

    # flow
    if args.execute and not args.confirm:
        print("Refusing to execute uploads: pass BOTH --execute and --confirm.")
        return 2
    ringo_dir = args.ringo_dir or default_ringo_dir()
    if not os.path.exists(os.path.join(ringo_dir, "organize.py")):
        print(f"Ringo project not found at {ringo_dir} (organize.py missing).")
        return 2
    sorted_dir = detect_sorted_dir(ringo_dir, args.sorted_dir)
    cmd = build_organize_command(ringo_dir, args.input, sorted_dir,
                                 backend=args.backend, ocr=not args.no_ocr)
    print("$ " + " ".join(cmd), flush=True)
    rc = subprocess.run(cmd, cwd=ringo_dir).returncode
    if rc != 0:
        print(f"Organizer exited with {rc}; not planning uploads.")
        return rc if rc else 1
    code, csv_path = _plan_cmd(args, ringo_dir, sorted_dir)
    if code != 0 or not csv_path:
        return code or 1
    if args.execute:
        args.plan = csv_path
        args.log_dir = "logs"
        args.limit = None
        return _upload_cmd(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
