"""Compress selected Drive videos (download -> transcode -> upload).

Used by the Drive tab's video picker: the user ticks which videos to
compress; this module downloads each (Drive API media download),
transcodes it locally with the shared bridge engine (cached), uploads
the result into the same folder, and — in replace mode — trashes the
original only after the upload is verified by returned size. Keep-both
mode leaves a `<stem>__compressed.mp4` alongside the original.
Editor permission is capability-checked per file before download.

Usage:
    python3 -m src.drive_compress --account Kurikooo \
        --ids-file selected.csv --mode keep|replace \
        [--crf 28] [--max-height 720] [--encoder auto] [--workers 2]
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from .ringo_bridge import VIDEO_EXTENSIONS, compress_video


def list_folder_videos(rows, account, root):
    """Inventory rows (videos) under root for one account, sorted by path."""
    root = str(root or "").strip().strip("/")
    out = []
    for r in rows:
        if account and str(r.get("account_id") or "") != str(account):
            continue
        path = str(r.get("path") or "").lstrip("/")
        if path != root and not path.startswith(root + "/"):
            continue
        mime = str(r.get("mimeType") or "")
        if mime.startswith("video/") or \
                os.path.splitext(path)[1].lower() in VIDEO_EXTENSIONS:
            out.append(r)
    out.sort(key=lambda r: str(r.get("path") or ""))
    return out


def _download(service, file_id, dest):
    from googleapiclient.http import MediaIoBaseDownload

    request = service.files().get_media(fileId=file_id)
    with open(dest, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request, chunksize=8 * 1024 * 1024)
        done = False
        while not done:
            _status, done = downloader.next_chunk()


def compress_selected(rows, service_factory, mode="keep", encoder="auto",
                      crf=28, max_height=720, preset="medium", workers=2,
                      log_dir="logs", download_fn=None):
    """Download -> compress -> upload (+trash original in replace mode).

    rows: inventory dicts with id/name/path/parents/size_int.
    Returns (done_count, errors, entries). Entries are undo-log dicts.
    """
    from .apply import _execute_with_retry

    download_fn = download_fn or _download
    thread_local = threading.local()

    def thread_svc(account):
        svcs = getattr(thread_local, "services", None)
        if svcs is None:
            svcs = thread_local.services = {}
        acct = account or ""
        if acct not in svcs:
            svcs[acct] = service_factory(acct)
        return svcs[acct]

    def _parent_id(row):
        tokens = [t for t in re.split(r"[\s,;\[\]'\"]+", str(row.get("parents") or "")) if t]
        return tokens[0] if tokens else None

    def _desired_name(row):
        stem = os.path.splitext(row.get("name") or "clip")[0]
        return f"{stem}__compressed.mp4" if mode == "keep" \
            else (row.get("name") or "clip.mp4")

    def _job(row):
        acct = row.get("account_id") or ""
        svc = thread_svc(acct)
        # Capability preflight (Editor shares only).
        caps_resp = _execute_with_retry(lambda: svc.files().get(
            fileId=row["id"], fields="capabilities(canEdit,canRename,canDelete)"))
        caps = (caps_resp or {}).get("capabilities") or {}
        if caps.get("canEdit") is False and caps.get("canRename") is False:
            raise PermissionError(
                f"no edit permission on {row.get('path')} (Viewer share?)")
        parent_id = _parent_id(row)
        if not parent_id:
            raise ValueError(f"no parent folder id for {row.get('path')}")
        safe_name = "".join(c if c.isalnum() or c in "-_." else "_"
                            for c in (row.get("name") or "clip.mp4")) or "clip.mp4"
        with tempfile.TemporaryDirectory(prefix="drive_compress_") as td:
            src = Path(td) / safe_name
            download_fn(svc, row["id"], src)
            dst = compress_video(src, encoder=encoder, crf=crf,
                                 max_height=max_height, preset=preset)
            if dst is None:
                raise RuntimeError(f"transcode failed for {row.get('path')}")
            from googleapiclient.http import MediaFileUpload
            media = MediaFileUpload(str(dst), mimetype="video/mp4",
                                    resumable=True, chunksize=8 * 1024 * 1024)
            created = _execute_with_retry(lambda: svc.files().create(
                body={"name": _desired_name(row), "parents": [parent_id]},
                media_body=media, fields="id,size"))
            created_size = None
            try:
                created_size = int((created or {}).get("size") or 0) or None
            except (TypeError, ValueError):
                created_size = None
            if created_size is not None and created_size != dst.stat().st_size:
                raise RuntimeError(
                    f"upload size mismatch for {row.get('path')} "
                    f"({created_size} != {dst.stat().st_size})")
            entry = {
                "event": "drive_compressed", "mode": mode,
                "account_id": acct, "original_id": row["id"],
                "original_path": row.get("path") or "",
                "compressed_id": (created or {}).get("id"),
                "compressed_name": _desired_name(row),
                "size_before": row.get("size_int") or "",
                "size_after": dst.stat().st_size,
                "ts": datetime.now(timezone.utc).isoformat(),
            }
            if mode == "replace":
                _execute_with_retry(lambda: svc.files().update(
                    fileId=row["id"], body={"trashed": True}))
                entry["original_trashed"] = True
            return entry

    from concurrent.futures import ThreadPoolExecutor, as_completed
    done_count = errors = 0
    entries = []
    with ThreadPoolExecutor(max_workers=max(1, int(workers or 1))) as pool:
        futures = [pool.submit(_job, r) for r in rows]
        for fut in as_completed(futures):
            try:
                entries.append(fut.result())
                done_count += 1
                print(f"progress {done_count}/{len(rows)} drive-compressing",
                      flush=True)
            except Exception as exc:
                errors += 1
                print(f"  FAILED drive-compress: {str(exc)[:300]}", flush=True)
    if entries:
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(
            log_dir, f"drive_compress_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
        with open(log_path, "w", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps(e) + "\n")
        print(f"Log: {log_path}")
    return done_count, errors, entries


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Compress selected Drive videos (download/transcode/upload)")
    parser.add_argument("--account", required=True)
    parser.add_argument("--ids-file", required=True,
                        help="CSV with file_id,name,path,parents,size_int columns")
    parser.add_argument("--mode", choices=["keep", "replace"], default="keep")
    parser.add_argument("--encoder", choices=["auto", "gpu", "cpu"],
                        default="auto")
    parser.add_argument("--crf", type=int, default=28)
    parser.add_argument("--max-height", type=int, default=720)
    parser.add_argument("--preset", default="medium")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--log-dir", default="logs")
    args = parser.parse_args(argv)

    with open(args.ids_file, newline="", encoding="utf-8") as f:
        selected = []
        for r in csv.DictReader(f):
            selected.append({
                "id": r.get("file_id") or r.get("id") or "",
                "name": r.get("current_name") or r.get("name") or "",
                "path": r.get("current_path") or r.get("path") or "",
                "parents": r.get("parents") or "",
                "size_int": r.get("size_bytes") or r.get("size_int") or "",
                "account_id": args.account,
            })
    selected = [r for r in selected if r["id"]]
    if not selected:
        print("No videos selected.")
        return 2
    from .auth import FULL_SCOPE, get_service_for_account

    def factory(account):
        return get_service_for_account(account, scopes=[FULL_SCOPE],
                                       config_path=args.config)

    done, errors, _entries = compress_selected(
        selected, factory, mode=args.mode, encoder=args.encoder,
        crf=args.crf, max_height=args.max_height, preset=args.preset,
        workers=args.workers, log_dir=args.log_dir)
    print(f"DRIVE_COMPRESS_TOTAL done={done} errors={errors}")
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
