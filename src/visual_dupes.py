"""Visual duplicate / similar-scene scanning from Drive thumbnails.

Read-only scan: downloads small Drive thumbnails (cached under
reports/thumb_cache/<file_id>), computes perceptual hashes, and
clusters files into:
  - IDENTICAL  (phash<=4, dhash<=10, color-hist close, same kind/aspect)
               -> trash/quarantine candidates (keeper = largest/best)
  - TIGHT GROUPS (phash<=10, or burst-name + phash<=16, same neighbourhood)
               -> physically grouped into a subfolder (never deleted)
  - Similar-name groups (normalized stems / sequential bursts) -> report

Outputs <prefix>_clusters.csv, <prefix>_plan.csv (shared_analysis
FIELDS, executable via execute_simplify_plan) and <prefix>_<date>.md.

Usage:
  python3 -m src.visual_dupes scan --inventory <csv> --scope pilot|share \
      --out-prefix reports/visual_pilot [--workers 16]
"""
from __future__ import annotations

import argparse
import csv
import io
import os
import re
import time
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import numpy as np
from PIL import Image

from .shared_analysis import FIELDS

FOLDER_MIME = "application/vnd.google-apps.folder"
EXCLUDE_PREFIXES = ("Share/Codes/", "Share/_Duplicates_ToReview/",
                    "Share/Unsorted/")
REPORT_ONLY_MOVE_PREFIXES = ("Share/Files_by_Type/",)

# ---------------- hashing ----------------
_DCT = None


def _dct_matrix(n=32):
    global _DCT
    if _DCT is None:
        k = np.arange(n).reshape(n, 1)
        x = np.arange(n).reshape(1, n)
        _DCT = np.cos(np.pi * (2 * x + 1) * k / (2 * n))
    return _DCT


def _pack_bits(bits):
    v = 0
    for b in bits:
        v = (v << 1) | (1 if b else 0)
    return v


def compute_hashes(img):
    """Return (phash, dhash, ahash, color_hist64) as ints / float array."""
    gray = img.convert("L")
    # pHash: 32x32 DCT, low 8x8 (DC zeroed before mean threshold)
    small = np.asarray(gray.resize((32, 32), Image.LANCZOS), dtype=np.float64)
    d = _dct_matrix() @ small @ _dct_matrix().T
    low = d[:8, :8].copy()
    low[0, 0] = 0
    phash = _pack_bits((low > low.mean()).flatten())
    # dHash: 9x8 horizontal gradient
    g = np.asarray(gray.resize((9, 8), Image.LANCZOS), dtype=np.int16)
    dhash = _pack_bits((g[:, :-1] > g[:, 1:]).flatten())
    # aHash: 8x8 mean
    a = np.asarray(gray.resize((8, 8), Image.LANCZOS), dtype=np.float64)
    ahash = _pack_bits((a > a.mean()).flatten())
    # color histogram 4x4x4
    rgb = np.asarray(img.convert("RGB").resize((32, 32), Image.LANCZOS))
    idx = ((rgb[:, :, 0] // 64) * 16 + (rgb[:, :, 1] // 64) * 4
           + (rgb[:, :, 2] // 64)).flatten()
    hist = np.bincount(idx, minlength=64).astype(np.float32) / float(idx.size)
    return phash, dhash, ahash, hist


def _thumb_url(link):
    link = str(link or "")
    if re.search(r"=s\d+$", link):
        return re.sub(r"=s\d+$", "=s512", link)
    return link


def _fetch_thumb(url, cache_path, retries=3):
    if os.path.exists(cache_path) and os.path.getsize(cache_path) > 0:
        with open(cache_path, "rb") as fh:
            return fh.read()
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "ringo-visual-scan/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            if data:
                os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                tmp = cache_path + ".tmp"
                with open(tmp, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, cache_path)
                return data
        except Exception as exc:  # noqa: BLE001 - retry transient HTTP errors
            last = exc
            time.sleep(1 + attempt * 2)
    raise last if last else RuntimeError("empty thumbnail")


def _popcount(x):
    return bin(int(x)).count("1")


# ---------------- union find ----------------
class _UF:
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, x):
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra

    def groups(self):
        out = defaultdict(list)
        for i in range(len(self.p)):
            out[self.find(i)].append(i)
        return [g for g in out.values() if len(g) > 1]


# ---------------- name grouping ----------------
_SEQ_RE = re.compile(r"^(.*?)[_ \-]?(\d+)$")


def _stem(name):
    return os.path.splitext(str(name or ""))[0]


def _norm_stem(name):
    s = _stem(name).lower().strip()
    for _ in range(3):
        s2 = re.sub(r"(\s*-\s*copy|\s*\(\d+\)|[_ \-]*\d+)$", "", s).strip()
        if s2 == s:
            break
        s = s2
    return s or _stem(name).lower()


def _name_core(name):
    """Source-identifying core of a filename: strip Ringo-style leading
    ``Category_YYYY-MM-DD_`` prefixes and trailing copy counters, so
    re-uploads of the same source file match, e.g.
    ``Anime_2026-12-24_1715351613491_1.jpg`` and
    ``Anime_2024-05-10_1715351613491.jpg`` both -> ``1715351613491``;
    ``Screenshot_20230202-210346.jpg`` and
    ``Anime_2023-02-02_Screenshot_20230202-210346.jpg`` both ->
    ``screenshot_20230202-210346``."""
    s = _stem(name).lower().strip()
    s = re.sub(r"^[a-z][a-z0-9 ]*?(?:[_ -]\d{4}-\d{2}-\d{2})[_ -]+", "", s)
    # strip "(1)" / "- copy" style suffixes repeatedly...
    for _ in range(3):
        s2 = re.sub(r"(\s*-\s*copy|\s*\(\d+\)|[_ \-]*copy)$", "", s).strip()
        if s2 == s:
            break
        s = s2
    # ...then exactly ONE trailing _<n> copy counter — never the
    # timestamp numbers that are part of the identifying core
    # (IMG_20230102_124030_849_1 -> IMG_20230102_124030_849).
    s = re.sub(r"_\d+$", "", s)
    return re.sub(r"[_ ]+", "_", s).strip("_")


def _seq_parts(name):
    m = _SEQ_RE.match(_stem(name).lower().strip())
    if not m:
        return None
    return m.group(1).strip("_ -"), int(m.group(2))


def _timestamp_from_name(name):
    m = re.search(r"(20\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})", str(name or ""))
    if not m:
        return None
    try:
        return datetime(*[int(x) for x in m.groups()])
    except ValueError:
        return None


def _neighbourhood(path):
    p = str(path or "")
    # Old + Memories share one camera pool (cross-folder bursts/duplicates)
    if p.startswith("Share/Old/") or p.startswith("Share/Memories/"):
        return "Share/_CameraPool"
    parts = p.split("/")
    return "/".join(parts[:2]) if len(parts) > 2 else "Share"


# ---------------- scope ----------------
def select_rows(rows, scope):
    def under(prefixes):
        return [r for r in rows
                if any(str(r.get("path") or "").startswith(p) for p in prefixes)]

    if scope == "pilot":
        sel = under(("Share/Old/", "Share/Memories/Camera/", "Share/Memes/"))
    elif scope == "share":
        sel = [r for r in rows if str(r.get("path") or "").startswith("Share/")]
    else:  # treat scope as a single prefix
        sel = under((str(scope).rstrip("/") + "/",))
    out = []
    for r in sel:
        p = str(r.get("path") or "")
        mime = str(r.get("mimeType") or "")
        if mime == FOLDER_MIME or not mime.startswith(("image/", "video/")):
            continue
        if p.startswith(EXCLUDE_PREFIXES):
            continue
        if not r.get("thumbnailLink"):
            continue
        out.append(r)
    return out


def _keeper_key(item):
    pixels = item["width"] * item["height"]
    try:
        size = int(item["row"].get("size_int") or 0)
    except (TypeError, ValueError):
        size = 0
    owned = str(item["row"].get("is_owned") or "").lower() not in ("false", "0")
    return (pixels, size, owned, str(item["row"].get("modifiedTime") or ""))


def _aspect_close(a, b):
    if not a["width"] or not a["height"] or not b["width"] or not b["height"]:
        return True
    ra, rb = a["width"] / a["height"], b["width"] / b["height"]
    return abs(ra - rb) <= 0.05 * max(ra, rb)


def _sanitize(name, limit=90):
    s = re.sub(r'[/\\:*?"<>|]', "-", str(name or ""))
    s = re.sub(r"\s+", " ", s).strip(" .-")
    return (s[:limit].strip() or "Group")


_LABEL_DROP = {"memes", "anime", "old", "kmc", "now", "received",
               "screenshot", "img", "vid", "image", "images", "file",
               "download", "photo", "picture", "pic", "media", "rb"}


def _group_label(keeper_row, parent=""):
    """Readable group label from the keeper filename, or the parent
    folder name when the filename is just a random id / timestamp
    (e.g. Memes_2023-03-25_KJwljIp7_4x.jpg, IMG20180121173838.jpg)."""
    stem = _stem(keeper_row.get("name") or "")
    tokens = [t for t in re.split(r"[^A-Za-z0-9]+", stem) if t]
    kept = []
    for t in tokens:
        low = t.lower()
        if low in _LABEL_DROP:
            continue
        if t.isdigit() or re.fullmatch(r"20\d{2}", t) or len(t) >= 6 and t.isdigit():
            continue
        if re.fullmatch(r"\d+x?", low) or re.fullmatch(r"[a-z]?\d+x", low):
            continue
        if len(t) >= 7 and any(c.isdigit() for c in t) and any(c.isalpha() for c in t):
            continue  # random upload id (KJwljIp7, s0mlqCjB, ...)
        if re.fullmatch(r"20\d{6,}.*", t):
            continue  # timestamp blob (20180121173838)
        kept.append(t)
    label = " ".join(kept).strip()
    # drop a leading leftover date (2023-03-25 -> tokens already filtered)
    if label and not any(c.isalpha() for c in label):
        label = ""
    if not label or label.lower() in ("img", "vid"):
        base = str(parent or "").rstrip("/").split("/")[-1] or "Group"
        label = re.sub(r"[_]+", " ", base).strip()
    if label.islower() or label.isupper():
        label = label.title()
    return _sanitize(label, 50) or "Group"


def _gray128(path):
    try:
        im = Image.open(path).convert("L").resize((128, 128), Image.LANCZOS)
        return np.asarray(im, dtype=np.float32)
    except Exception:  # noqa: BLE001
        return None


def _pixel_diff(a_gray, b_gray):
    """(mean abs diff, fraction of pixels differing by >25) at 128px."""
    if a_gray is None or b_gray is None:
        return None, None
    d = np.abs(a_gray - b_gray)
    return float(d.mean()), float((d > 25).mean())


def _group_date(row):
    created = str(row.get("createdTime") or "")
    if re.match(r"20\d{2}-\d{2}-\d{2}", created):
        return created[:10]
    ts = _timestamp_from_name(row.get("name") or "")
    if ts:
        return ts.date().isoformat()
    m = re.search(r"(20\d{2})[-_](\d{2})[-_](\d{2})", str(row.get("name") or ""))
    if m:
        return "-".join(m.groups())
    return ""


# ---------------- scan ----------------
def scan(rows, scope, out_prefix, workers=16, cache_dir="reports/thumb_cache"):
    items_rows = select_rows(rows, scope)
    print(f"scope={scope}: {len(items_rows)} image/video files with thumbnails",
          flush=True)

    def _work(r):
        cache_path = os.path.join(cache_dir, f"{r.get('id')}.jpg")
        data = _fetch_thumb(_thumb_url(r.get("thumbnailLink")), cache_path)
        img = Image.open(io.BytesIO(data))
        img.load()
        ph, dh, ah, hist = compute_hashes(img)
        return r, ph, dh, ah, hist, cache_path

    items = []
    failures = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(_work, r): r for r in items_rows}
        done = 0
        for fut in as_completed(futs):
            done += 1
            try:
                r, ph, dh, ah, hist, cache_path = fut.result()
            except Exception as exc:  # noqa: BLE001
                failures += 1
                if failures <= 5:
                    print(f"  thumb failed {futs[fut].get('path')}: {str(exc)[:120]}",
                          flush=True)
                continue
            try:
                w = int(r.get("width") or 0); h = int(r.get("height") or 0)
            except (TypeError, ValueError):
                w = h = 0
            try:
                dur = int(r.get("durationMillis") or 0)
            except (TypeError, ValueError):
                dur = 0
            items.append({
                "row": r, "phash": ph, "dhash": dh, "ahash": ah, "hist": hist,
                "width": w, "height": h, "duration": dur,
                "thumb_path": cache_path,
                "kind": "video" if str(r.get("mimeType") or "").startswith("video/") else "image",
                "hood": _neighbourhood(r.get("path")),
                "parent": os.path.dirname(str(r.get("path") or "").lstrip("/")),
            })
            if done % 500 == 0:
                print(f"  hashed {done}/{len(items_rows)} (failures={failures})",
                      flush=True)
    print(f"hashed {len(items)} files, failures={failures}", flush=True)
    n = len(items)
    if n == 0:
        return {"items": 0}

    ph_arr = np.array([it["phash"] for it in items], dtype=np.uint64)
    hist_arr = np.stack([it["hist"] for it in items]).astype(np.float32)

    # sequential-name burst pairs (same neighbourhood + prefix, close numbers/times)
    burst_pairs = set()
    by_seq = defaultdict(list)
    for idx, it in enumerate(items):
        sp = _seq_parts(it["row"].get("name") or "")
        if sp:
            by_seq[(it["hood"], sp[0])].append((sp[1], idx))
    for lst in by_seq.values():
        lst.sort()
        for (n1, i1), (n2, i2) in zip(lst, lst[1:]):
            if 0 < n2 - n1 <= 10:
                burst_pairs.add((min(i1, i2), max(i1, i2)))
    # timestamp-name pairs within 5 minutes, same neighbourhood
    by_ts = defaultdict(list)
    for idx, it in enumerate(items):
        ts = _timestamp_from_name(it["row"].get("name") or "")
        if ts:
            by_ts[it["hood"]].append((ts, idx))
    for lst in by_ts.values():
        lst.sort()
        for (t1, i1), (t2, i2) in zip(lst, lst[1:]):
            if 0 <= (t2 - t1).total_seconds() <= 300:
                burst_pairs.add((min(i1, i2), max(i1, i2)))

    uf_tight = _UF(n)
    pair_cache = {}

    def metrics(i, j):
        key = (min(i, j), max(i, j))
        if key not in pair_cache:
            a, b = items[key[0]], items[key[1]]
            pair_cache[key] = (
                _popcount(a["phash"] ^ b["phash"]),
                _popcount(a["dhash"] ^ b["dhash"]),
                _popcount(a["ahash"] ^ b["ahash"]),
                float(np.abs(a["hist"] - b["hist"]).sum()),
            )
        return pair_cache[key]

    print("comparing hashes...", flush=True)
    for i in range(n):
        if i + 1 >= n:
            break
        dists = np.bitwise_count(ph_arr[i + 1:] ^ ph_arr[i])
        for off in np.flatnonzero(dists <= 16):
            j = i + 1 + int(off)
            pd, dd, _ad, hist_l1 = metrics(i, j)
            a, b = items[i], items[j]
            same_kind = a["kind"] == b["kind"]
            identical = (pd <= 4 and dd <= 10 and hist_l1 <= 0.30
                         and same_kind and _aspect_close(a, b))
            if identical:
                uf_tight.union(i, j)
                continue
            if a["hood"] != b["hood"]:
                continue
            tight = pd <= 10 and dd <= 14 and hist_l1 <= 0.55
            burst = ((i, j) in burst_pairs and pd <= 16 and dd <= 20
                     and hist_l1 <= 0.65)
            if tight or burst:
                uf_tight.union(i, j)
    clusters = uf_tight.groups()
    print(f"tight/identical clusters: {len(clusters)} covering "
          f"{sum(len(c) for c in clusters)} files", flush=True)

    # name-only groups (report)
    name_groups = defaultdict(list)
    for idx, it in enumerate(items):
        name_groups[(it["hood"], _norm_stem(it["row"].get("name") or ""))].append(idx)
    name_groups = {k: v for k, v in name_groups.items() if len(v) > 1}

    # ---- build cluster records + action plan ----
    cluster_records = []   # per member dicts for CSV/MD
    plan_rows = []

    def plan_row(it, action, desired_parent, reason, keeper_path=""):
        r = it["row"]
        return {
            "action": action, "account_id": r.get("account_id") or "arnocodev",
            "file_id": r.get("id") or "", "current_path": r.get("path") or "",
            "current_name": r.get("name") or "", "current_parent_path": it["parent"],
            "desired_name": r.get("name") or "",
            "desired_parent_path": desired_parent, "keeper_path": keeper_path,
            "reason": reason, "owner_email": r.get("owner_email") or "",
        }

    n_identical_extras = 0
    n_group_moves = 0
    skipped_big = skipped_ft = 0
    clusters_sorted = sorted(clusters, key=lambda c: -len(c))
    for ci, members in enumerate(clusters_sorted, 1):
        members_sorted = sorted(members, key=lambda i: _keeper_key(items[i]),
                                reverse=True)
        keeper_idx = members_sorted[0]
        keeper = items[keeper_idx]
        keeper_path = keeper["row"].get("path") or ""
        big = len(members_sorted) > 20
        if big:
            skipped_big += 1
        extras = []
        keeper_gray = None
        keeper_gray_loaded = False
        for idx in members_sorted[1:]:
            pd, dd, _ad, hist_l1 = metrics(keeper_idx, idx)
            it = items[idx]
            # Pixel-level verification: phash alone matches meme variants
            # (different captions) and burst frames. A true re-saved copy
            # differs by MAD<=3 at 128px with <=3% of pixels changing
            # strongly; caption/pose changes and burst motion exceed this
            # by a wide margin (measured on the pilot: median true-copy
            # MAD 0.55 vs burst/meme-variant MAD 5-34).
            mad, diff25 = None, None
            if pd <= 4 and dd <= 10 and hist_l1 <= 0.30 \
                    and it["kind"] == keeper["kind"] and _aspect_close(keeper, it):
                if not keeper_gray_loaded:
                    keeper_gray = _gray128(keeper["thumb_path"])
                    keeper_gray_loaded = True
                mad, diff25 = _pixel_diff(keeper_gray,
                                          _gray128(it["thumb_path"]))
            dur_ok = True
            if it["kind"] == "video" and keeper.get("duration") and it.get("duration"):
                dur_ok = abs(it["duration"] - keeper["duration"]) <= max(
                    2000, 0.02 * keeper["duration"])
            is_ident = (pd <= 4 and dd <= 10 and hist_l1 <= 0.30
                        and it["kind"] == keeper["kind"]
                        and _aspect_close(keeper, it) and dur_ok
                        and mad is not None and mad <= 3.0
                        and diff25 is not None and diff25 <= 0.03)
            if is_ident and not big:
                extras.append(idx)
            cluster_records.append({
                "cluster": ci, "role": "extra_identical" if idx in extras else "group_member",
                "file_id": it["row"].get("id"), "path": it["row"].get("path"),
                "name": it["row"].get("name"), "kind": it["kind"],
                "width": it["width"], "height": it["height"],
                "size_int": it["row"].get("size_int"),
                "owner_email": it["row"].get("owner_email"),
                "phash_to_keeper": pd, "dhash_to_keeper": dd,
                "hist_l1_to_keeper": round(hist_l1, 3),
                "mad128_to_keeper": round(mad, 2) if mad is not None else "",
                "diff25_to_keeper": round(diff25, 3) if diff25 is not None else "",
                "keeper_path": keeper_path if idx != keeper_idx else "",
                "cluster_size": len(members_sorted),
            })
        cluster_records.append({
            "cluster": ci, "role": "keeper",
            "file_id": keeper["row"].get("id"), "path": keeper_path,
            "name": keeper["row"].get("name"), "kind": keeper["kind"],
            "width": keeper["width"], "height": keeper["height"],
            "size_int": keeper["row"].get("size_int"),
            "owner_email": keeper["row"].get("owner_email"),
            "phash_to_keeper": 0, "dhash_to_keeper": 0, "hist_l1_to_keeper": 0,
            "mad128_to_keeper": 0, "diff25_to_keeper": 0,
            "keeper_path": "", "cluster_size": len(members_sorted),
        })

        for idx in extras:
            it = items[idx]
            pd, dd, _ad, hist_l1 = metrics(keeper_idx, idx)
            rec = next((r for r in cluster_records
                        if r["file_id"] == it["row"].get("id")
                        and r["cluster"] == ci), {})
            plan_rows.append(plan_row(
                it, "trash_file", it["parent"],
                f"visual identical to keeper (phash={pd} dhash={dd} "
                f"hist={hist_l1:.2f} mad128={rec.get('mad128_to_keeper')} "
                f"diff25={rec.get('diff25_to_keeper')}): {keeper_path}",
                keeper_path))
            n_identical_extras += 1

        remaining = [i for i in members_sorted if i not in set(extras)]
        if len(remaining) < 2 or big:
            continue
        if any(str(items[i]["row"].get("path") or "").startswith(
                REPORT_ONLY_MOVE_PREFIXES) for i in remaining):
            skipped_ft += 1
            continue
        parent_counter = Counter(items[i]["parent"] for i in remaining)
        dest_parent = parent_counter.most_common(1)[0][0]
        if dest_parent in ("Share", ""):
            continue
        date_s = _group_date(keeper["row"]) or "undated"
        label = _group_label(keeper["row"], parent=dest_parent)
        group_name = _sanitize(f"{date_s} - {label} ({len(remaining)} files)")
        dest = f"{dest_parent}/{group_name}"
        for idx in remaining:
            it = items[idx]
            if it["parent"] == dest:
                continue
            plan_rows.append(plan_row(
                it, "move_file", dest,
                f"similar-scene group #{ci} with {len(remaining)} files "
                f"(keeper: {keeper_path})", keeper_path))
            n_group_moves += 1

    # ---- write outputs ----
    os.makedirs(os.path.dirname(out_prefix) or ".", exist_ok=True)
    hashes_csv = out_prefix + "_hashes.csv"
    with open(hashes_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["file_id", "path", "phash", "dhash", "ahash", "width", "height"])
        for it in items:
            w.writerow([it["row"].get("id"), it["row"].get("path"),
                        format(it["phash"], "016x"), format(it["dhash"], "016x"),
                        format(it["ahash"], "016x"), it["width"], it["height"]])
    clusters_csv = out_prefix + "_clusters.csv"
    with open(clusters_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(cluster_records[0].keys())
                           if cluster_records else ["cluster"])
        w.writeheader(); w.writerows(cluster_records)
    plan_csv = out_prefix + "_plan.csv"
    with open(plan_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader(); w.writerows(plan_rows)

    when = datetime.now().date().isoformat()
    md_path = f"{out_prefix}_{when}.md"
    lines = [
        f"# Visual duplicates / similar scenes — scope `{scope}`",
        "",
        f"- Scanned: {n} image/video files (thumbnail failures: {failures})",
        f"- Tight clusters: {len(clusters)} covering {sum(len(c) for c in clusters)} files",
        f"- Identical extras (trash/quarantine candidates): {n_identical_extras}",
        f"- Group moves planned: {n_group_moves} files "
        f"(clusters skipped as too big: {skipped_big}, in Files_by_Type: {skipped_ft})",
        f"- Similar-name groups (report only): {len(name_groups)}",
        f"- Plan CSV: `{plan_csv}` · Clusters CSV: `{clusters_csv}`",
        "",
        "## Identical clusters (keeper keeps best quality/largest)",
    ]
    by_cluster = defaultdict(list)
    for rec in cluster_records:
        by_cluster[rec["cluster"]].append(rec)
    shown = 0
    for ci, recs in sorted(by_cluster.items()):
        if not any(r["role"] == "extra_identical" for r in recs):
            continue
        shown += 1
        if shown > 300:
            lines.append(f"- … ({sum(1 for c in by_cluster.values() if any(r['role']=='extra_identical' for r in c)) - 300} more identical clusters in CSV)")
            break
        lines.append(f"### Cluster {ci} ({len(recs)} files)")
        for r in recs:
            lines.append(f"- [{r['role']}] `{r['path']}` "
                         f"({r['width']}x{r['height']}, {r['size_int']} B, "
                         f"phash→keeper {r['phash_to_keeper']})")
    lines += ["", "## Similar-scene groups (physical grouping planned)", ""]
    shown = 0
    for ci, recs in sorted(by_cluster.items()):
        members = [r for r in recs if r["role"] != "extra_identical"]
        if len(members) < 2 or not any(r["role"] == "group_member" for r in recs):
            continue
        shown += 1
        if shown > 300:
            lines.append("- … (more groups in CSV/plan)")
            break
        lines.append(f"- Group #{ci} ({len(members)} files): "
                     + ", ".join(f"`{r['path']}`" for r in members))
    lines += ["", "## Similar-name groups (report only, largest first)", ""]
    for (hood, stem), idxs in sorted(name_groups.items(),
                                     key=lambda kv: -len(kv[1]))[:100]:
        if len(idxs) > 50:
            lines.append(f"- `{hood}` stem `{stem}`: {len(idxs)} files (too broad to group)")
        else:
            lines.append(f"- `{hood}` stem `{stem}` ({len(idxs)}): "
                         + ", ".join(f"`{items[i]['row'].get('name')}`" for i in idxs[:12]))
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print(f"clusters={len(clusters)} identical_extras={n_identical_extras} "
          f"group_moves={n_group_moves} plan_rows={len(plan_rows)}")
    print(f"wrote {hashes_csv}\n      {clusters_csv}\n      {plan_csv}\n      {md_path}")
    return {"items": n, "failures": failures, "clusters": len(clusters),
            "identical_extras": n_identical_extras, "group_moves": n_group_moves,
            "name_groups": len(name_groups), "plan": plan_csv, "md": md_path}


def scan_identical2(rows, scope, out_prefix, workers=16,
                    cache_dir="reports/thumb_cache"):
    """Second-pass identical-copy hunt (trash/quarantine only).

    Pass 1's keeper-only check with MAD<=3 missed genuine re-saved /
    re-uploaded copies that (a) score MAD 3-4 after resizing while
    almost no pixels actually change, (b) sit inside large chained
    template clusters where they match a non-keeper twin, or (c) share
    the source-identifying name core (epoch-ms / screenshot timestamp
    tail) across different Ringo upload names. This pass unions
    member-to-member verified pairs anywhere in scope:

      hash gate: phash<=4/dhash<=10/hist<=0.30, or same name-core with
                 phash<=10/dhash<=16/hist<=0.45
      pixel gate: MAD<=3 & diff25<=3%, OR MAD<=6 & diff25<=1%
                 (resized recompress), OR same name-core with
                 MAD<=8 & diff25<=2%
      plus same kind, aspect within 5%, video durations within 2%.

    No group moves are planned — similar-but-distinct files stay put.
    """
    # Osu skin internals are excluded entirely: animation-frame
    # sequences (play-skip-144..149, menu-back-22..48) and assets
    # repeated per skin are structural by design, not duplicates —
    # the same reason Codes is report-only in select_rows.
    items_rows = [r for r in select_rows(rows, scope)
                  if not str(r.get("path") or "").startswith("Share/Games/Osu/")]
    print(f"identical2 scope={scope}: {len(items_rows)} files (Osu excluded)",
          flush=True)

    def _work(r):
        cache_path = os.path.join(cache_dir, f"{r.get('id')}.jpg")
        data = _fetch_thumb(_thumb_url(r.get("thumbnailLink")), cache_path)
        img = Image.open(io.BytesIO(data))
        img.load()
        ph, dh, ah, hist = compute_hashes(img)
        return r, ph, dh, ah, hist, cache_path

    items = []
    failures = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(_work, r): r for r in items_rows}
        done = 0
        for fut in as_completed(futs):
            done += 1
            try:
                r, ph, dh, ah, hist, cache_path = fut.result()
            except Exception as exc:  # noqa: BLE001
                failures += 1
                if failures <= 5:
                    print(f"  thumb failed {futs[fut].get('path')}: {str(exc)[:120]}",
                          flush=True)
                continue
            try:
                w = int(r.get("width") or 0); h = int(r.get("height") or 0)
            except (TypeError, ValueError):
                w = h = 0
            try:
                dur = int(r.get("durationMillis") or 0)
            except (TypeError, ValueError):
                dur = 0
            items.append({
                "row": r, "phash": ph, "dhash": dh, "ahash": ah, "hist": hist,
                "width": w, "height": h, "duration": dur,
                "thumb_path": cache_path,
                "kind": "video" if str(r.get("mimeType") or "").startswith("video/") else "image",
                "parent": os.path.dirname(str(r.get("path") or "").lstrip("/")),
            })
            if done % 1000 == 0:
                print(f"  hashed {done}/{len(items_rows)} (failures={failures})",
                      flush=True)
    print(f"hashed {len(items)} files, failures={failures}", flush=True)
    n = len(items)
    if n == 0:
        return {"items": 0}

    cores = [_name_core(it["row"].get("name") or "") for it in items]

    def _core_eq(i, j):
        c = cores[i]
        return bool(c) and c == cores[j] and len(c) >= 8 \
            and any(ch.isdigit() for ch in c)

    def _metrics(i, j):
        a, b = items[i], items[j]
        return (_popcount(a["phash"] ^ b["phash"]),
                _popcount(a["dhash"] ^ b["dhash"]),
                _popcount(a["ahash"] ^ b["ahash"]),
                float(np.abs(a["hist"] - b["hist"]).sum()))

    gray_cache = {}

    def _get_gray(i):
        if i not in gray_cache:
            if len(gray_cache) > 3000:
                gray_cache.clear()
            gray_cache[i] = _gray128(items[i]["thumb_path"])
        return gray_cache[i]

    def _verified(i, j):
        a, b = items[i], items[j]
        pd, dd, _ad, hist_l1 = _metrics(i, j)
        core_eq = _core_eq(i, j)
        info = {"pd": pd, "dd": dd, "hist": hist_l1,
                "mad": None, "diff": None, "core_eq": core_eq}
        if a["kind"] != b["kind"] or not _aspect_close(a, b):
            return False, info
        if a["kind"] == "video" and a.get("duration") and b.get("duration"):
            if abs(a["duration"] - b["duration"]) > max(
                    2000, 0.02 * max(a["duration"], b["duration"])):
                return False, info
        hash_ok = (pd <= 4 and dd <= 10 and hist_l1 <= 0.30) or \
            (core_eq and pd <= 10 and dd <= 16 and hist_l1 <= 0.45)
        if not hash_ok:
            return False, info
        mad, diff = _pixel_diff(_get_gray(i), _get_gray(j))
        info["mad"], info["diff"] = mad, diff
        if mad is None or diff is None:
            return False, info
        ok = (mad <= 3.0 and diff <= 0.03) \
            or (mad <= 6.0 and diff <= 0.01) \
            or (core_eq and mad <= 8.0 and diff <= 0.02)
        return ok, info

    # candidate pairs: globally close phashes + same name-core groups
    ph_arr = np.array([it["phash"] for it in items], dtype=np.uint64)
    candidates = set()
    print("finding candidate pairs...", flush=True)
    for i in range(n - 1):
        dists = np.bitwise_count(ph_arr[i + 1:] ^ ph_arr[i])
        for off in np.flatnonzero(dists <= 10):
            candidates.add((i, i + 1 + int(off)))
    core_groups = defaultdict(list)
    for idx, c in enumerate(cores):
        if len(c) >= 8 and any(ch.isdigit() for ch in c):
            core_groups[(c, items[idx]["kind"])].append(idx)
    n_core_pairs = 0
    for idxs in core_groups.values():
        if len(idxs) > 12:
            continue  # generic core safety cap; true twins are small groups
        for x in range(len(idxs)):
            for y in range(x + 1, len(idxs)):
                candidates.add((min(idxs[x], idxs[y]), max(idxs[x], idxs[y])))
                n_core_pairs += 1
    print(f"candidates: {len(candidates)} pairs ({n_core_pairs} name-core)",
          flush=True)

    uf = _UF(n)
    pair_info = {}
    for (i, j) in sorted(candidates):
        ok, info = _verified(i, j)
        info["ok"] = ok
        pair_info[(i, j)] = info
        if ok:
            uf.union(i, j)
    subclusters = sorted(uf.groups(), key=lambda g: -len(g))
    print(f"identical subclusters: {len(subclusters)} covering "
          f"{sum(len(c) for c in subclusters)} files", flush=True)

    def _rec(ci, idx, role, keeper_path, info, cluster_size):
        it = items[idx]
        return {
            "cluster": ci, "role": role,
            "file_id": it["row"].get("id"), "path": it["row"].get("path"),
            "name": it["row"].get("name"), "kind": it["kind"],
            "width": it["width"], "height": it["height"],
            "size_int": it["row"].get("size_int"),
            "owner_email": it["row"].get("owner_email"),
            "phash_to_keeper": info.get("pd", 0) if info else 0,
            "dhash_to_keeper": info.get("dd", 0) if info else 0,
            "hist_l1_to_keeper": round(info.get("hist", 0), 3) if info else 0,
            "mad128_to_keeper": round(info["mad"], 2) if info and info.get("mad") is not None else "",
            "diff25_to_keeper": round(info["diff"], 3) if info and info.get("diff") is not None else "",
            "keeper_path": keeper_path,
            "cluster_size": cluster_size,
            "name_core": cores[idx],
        }

    cluster_records = []
    plan_rows = []
    n_extras = 0
    for ci, members in enumerate(subclusters, 1):
        ms = sorted(members, key=lambda i: _keeper_key(items[i]), reverse=True)
        keeper_idx = ms[0]
        keeper_path = items[keeper_idx]["row"].get("path") or ""
        cluster_records.append(_rec(ci, keeper_idx, "keeper", "",
                                    {"pd": 0, "dd": 0, "hist": 0,
                                     "mad": 0, "diff": 0}, len(ms)))
        for idx in ms[1:]:
            key = (min(keeper_idx, idx), max(keeper_idx, idx))
            info = pair_info.get(key)
            if info is None:
                pd, dd, _ad, hist_l1 = _metrics(keeper_idx, idx)
                info = {"pd": pd, "dd": dd, "hist": hist_l1,
                        "mad": None, "diff": None, "core_eq": _core_eq(keeper_idx, idx)}
                if pd <= 10:
                    mad, diff = _pixel_diff(_get_gray(keeper_idx), _get_gray(idx))
                    info["mad"], info["diff"] = mad, diff
            # Only members DIRECTLY verified against the keeper are
            # trash candidates. Members chained in via a third file
            # (A~B, B~C but A not directly verified vs C) stay as
            # group members — transitivity is not trusted for deletes.
            direct_ok = bool(info.get("ok"))
            cluster_records.append(_rec(
                ci, idx, "extra_identical" if direct_ok else "group_member",
                keeper_path, info, len(ms)))
            if not direct_ok:
                continue
            it = items[idx]
            r = it["row"]
            plan_rows.append({
                "action": "trash_file",
                "account_id": r.get("account_id") or "arnocodev",
                "file_id": r.get("id") or "", "current_path": r.get("path") or "",
                "current_name": r.get("name") or "",
                "current_parent_path": it["parent"],
                "desired_name": r.get("name") or "",
                "desired_parent_path": it["parent"],
                "keeper_path": keeper_path,
                "reason": (f"visual identical (pass2 phash={info['pd']} "
                           f"dhash={info['dd']} hist={info['hist']:.2f} "
                           f"mad128={info['mad']} diff25={info['diff']} "
                           f"name_core={cores[idx]!r} "
                           f"core_eq={info['core_eq']}): {keeper_path}"),
                "owner_email": r.get("owner_email") or "",
            })
            n_extras += 1

    os.makedirs(os.path.dirname(out_prefix) or ".", exist_ok=True)
    clusters_csv = out_prefix + "_clusters.csv"
    with open(clusters_csv, "w", newline="", encoding="utf-8") as f:
        fields = list(cluster_records[0].keys()) if cluster_records else ["cluster"]
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader(); w.writerows(cluster_records)
    plan_csv = out_prefix + "_plan.csv"
    with open(plan_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader(); w.writerows(plan_rows)

    when = datetime.now().date().isoformat()
    md_path = f"{out_prefix}_{when}.md"
    lines = [
        f"# Visual identical pass 2 — scope `{scope}`",
        "",
        f"- Scanned: {n} image/video files (thumbnail failures: {failures})",
        f"- Candidate pairs: {len(candidates)} ({n_core_pairs} same name-core)",
        f"- Identical subclusters: {len(subclusters)} covering "
        f"{sum(len(c) for c in subclusters)} files",
        f"- Identical extras (trash/quarantine candidates): {n_extras}",
        "- No group moves in this pass — similar-but-distinct files stay put.",
        f"- Plan CSV: `{plan_csv}` · Clusters CSV: `{clusters_csv}`",
        "",
        "## Identical subclusters (keeper = largest/best quality)",
    ]
    by_cluster = defaultdict(list)
    for rec in cluster_records:
        by_cluster[rec["cluster"]].append(rec)
    shown = 0
    for ci, recs in sorted(by_cluster.items()):
        shown += 1
        if shown > 400:
            lines.append(f"- … ({len(by_cluster) - 400} more subclusters in CSV)")
            break
        lines.append(f"### Subcluster {ci} ({len(recs)} files, core `{recs[0]['name_core']}`)")
        for r in recs:
            lines.append(f"- [{r['role']}] `{r['path']}` "
                         f"({r['width']}x{r['height']}, {r['size_int']} B, "
                         f"phash→keeper {r['phash_to_keeper']}, "
                         f"mad {r['mad128_to_keeper']}, diff {r['diff25_to_keeper']})")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"subclusters={len(subclusters)} extras={n_extras} plan_rows={len(plan_rows)}")
    print(f"wrote {clusters_csv}\n      {plan_csv}\n      {md_path}")
    return {"items": n, "failures": failures, "subclusters": len(subclusters),
            "identical_extras": n_extras, "plan": plan_csv, "md": md_path}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Visual duplicate scan (read-only)")
    ap.add_argument("cmd", choices=["scan", "identical2"])
    ap.add_argument("--inventory", required=True)
    ap.add_argument("--scope", default="pilot",
                    help="pilot | share | <Share/... prefix>")
    ap.add_argument("--out-prefix", required=True)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--cache-dir", default="reports/thumb_cache")
    args = ap.parse_args(argv)
    with open(args.inventory, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if args.cmd == "identical2":
        scan_identical2(rows, args.scope, args.out_prefix,
                        workers=args.workers, cache_dir=args.cache_dir)
    else:
        scan(rows, args.scope, args.out_prefix, workers=args.workers,
             cache_dir=args.cache_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
