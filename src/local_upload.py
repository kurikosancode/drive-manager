"""Local PC -> cloud routing (Phase 4 follow-up).

Input any PC file or folder, customize destinations per source folder
(routing.yaml `overrides:` via the GUI Routing tab, else routing.yaml
rules), then upload a verified COPY preserving the folder tree.
Local originals are never moved or deleted. Unmatched source folders
become review rows - nothing uploads without a destination.

Usage:
    python3 -m src.local_upload --input ~/Pictures/Vacation \
        --input ~/Documents/report.pdf
    python3 -m src.local_upload --plan reports/local_upload_plan_<date>.csv
    python3 -m src.local_upload --plan <csv> --execute --confirm
"""
import argparse
import csv
import json
import os
from collections import Counter
from datetime import date

from .routing import (
    find_override,
    load_routing_config,
    load_routing_rules,
    resolve_target_account,
    rule_matches,
)

EXCLUDE_DIRS = {"__pycache__", ".git", ".venv", "node_modules"}
FIELDS = ["action", "source_folder", "ringo_category", "file_name",
          "local_path", "size_bytes", "target_account", "target_folder",
          "rule_name", "needs_export", "reason"]


def _entry(local_path, rel_path, source_folder, source_keys):
    return {
        "category": source_folder,  # reused by the bridge uploader fields
        "source_folder": source_folder,
        "source_keys": source_keys,
        "local_path": local_path,
        "file_name": os.path.basename(local_path),
        "rel_path": rel_path,
        "rel_parent": os.path.dirname(rel_path),
        "size_bytes": os.path.getsize(local_path),
    }


def scan_local_inputs(paths):
    """Files/folders -> upload entries with override source keys.

    For a folder input, override keys are: the input folder's name,
    its first-level subfolder (or the input name for loose files in
    the root), the relative parent path, and "<input>/<parent>" for
    nested subfolders like Vacation/2024.
    """
    entries = []
    for raw in paths:
        path = os.path.abspath(os.path.expanduser(str(raw)))
        if os.path.isfile(path):
            parent_name = os.path.basename(os.path.dirname(path)) or path
            entries.append(_entry(path, os.path.basename(path),
                                  parent_name, [parent_name]))
        elif os.path.isdir(path):
            input_name = os.path.basename(path.rstrip(os.sep)) or path
            for dirpath, dirnames, filenames in os.walk(path):
                dirnames[:] = [d for d in dirnames
                               if d not in EXCLUDE_DIRS and not d.startswith(".")]
                for fn in sorted(filenames):
                    if fn.startswith("."):
                        continue
                    full = os.path.join(dirpath, fn)
                    rel = os.path.relpath(full, path)
                    rel_parent = os.path.dirname(rel)
                    source = rel_parent.split(os.sep)[0] if rel_parent else input_name
                    keys = [input_name, source]
                    if rel_parent:
                        keys += [rel_parent.replace(os.sep, "/"),
                                 f"{input_name}/{rel_parent.replace(os.sep, '/')}"]
                    deduped = list(dict.fromkeys(keys))
                    entries.append(_entry(full, rel, source, deduped))
        else:
            raise FileNotFoundError(f"input path not found: {raw}")
    entries.sort(key=lambda e: e["local_path"])
    return entries


def _layout_folder(base, rel_parent, local_path, options=None):
    """base + optional year/month segment + preserved relative parent."""
    parts = [p for p in [str(base or "")] if p]
    opts = options or {}
    if opts.get("by_year") or opts.get("by_month"):
        from .ringo_bridge import _file_date
        day = _file_date(local_path)
        if opts.get("by_year"):
            parts.append(str(day.year))
        if opts.get("by_month"):
            parts.append(f"{day.month:02d}")
    if rel_parent:
        parts.append(str(rel_parent).replace(os.sep, "/"))
    return "/".join(parts)


def build_local_plan(entries, rules, overrides=None, quotas=None, known_accounts=None,
                     target_folder_override=None, target_account_override=None,
                     options=None):
    """Rows for src.ringo_bridge's uploader (action=upload/review/skip)."""
    quotas = quotas or {}
    known = set(known_accounts) if known_accounts is not None else None
    opts = options or {}
    disabled_lower = {str(c).lower() for c in (opts.get("disabled_categories") or set())}
    skip_ext_global = {str(x).lower() if str(x).startswith(".") else "." + str(x).lower()
                       for x in (opts.get("skip_extensions") or set())}
    rows = []
    for e in entries:
        synthetic = {
            "name": e["file_name"],
            "path": e["rel_path"].replace(os.sep, "/"),
            "ringo_category": e["source_folder"],
            "category": "", "account_id": "", "mimeType": "",
            "top_level": e["source_folder"],
        }
        rule = find_override(synthetic, overrides,
                             source_keys=e.get("source_keys")) or next(
                                 (r for r in rules if rule_matches(synthetic, r)), None)
        _ext = os.path.splitext(e["file_name"])[1].lower()
        _skip_reason = None
        if str(e["source_folder"]).lower() in disabled_lower:
            _skip_reason = f"source folder disabled in upload options: {e['source_folder']}"
        elif _ext and _ext in skip_ext_global:
            _skip_reason = f"extension skipped globally: {_ext}"
        base = {
            "source_folder": e["source_folder"],
            "ringo_category": e["source_folder"],
            "file_name": e["file_name"],
            "local_path": e["local_path"],
            "size_bytes": e["size_bytes"],
            "needs_export": "false",
        }
        if _skip_reason:
            rows.append({**base, "action": "skip", "target_account": "",
                         "target_folder": "", "rule_name": "",
                         "reason": _skip_reason})
            continue
        if target_folder_override is not None:
            # Explicit destination (unsorted upload): every file goes to
            # the chosen Drive directory, preserving its relative tree.
            if target_account_override:
                acct, why = target_account_override, "explicit account"
            elif rule is not None:
                acct, why = resolve_target_account(rule, quotas)
            else:
                acct, why = "main", "explicit destination (default account)"
            out_action = "upload"
            if acct is None:
                out_action, why = "review", why + "; unresolved target"
            elif known is not None and acct not in known:
                out_action, why = "review", why + "; unknown target account"
            rows.append({**base, "action": out_action,
                         "target_account": acct or "",
                         "target_folder": _layout_folder(
                             target_folder_override, e.get("rel_parent"),
                             e["local_path"], opts),
                         "rule_name": "",
                         "reason": f"explicit destination: {why}"})
            continue
        if rule is None:
            rows.append({**base, "action": "review", "target_account": "",
                         "target_folder": "", "rule_name": "",
                         "reason": f"no override/rule for source folder "
                                   f"'{e['source_folder']}' - assign one in "
                                   f"the GUI Routing tab or routing.yaml overrides"})
            continue
        action = str(rule.get("action") or "copy").lower()
        target_account, why = resolve_target_account(rule, quotas)
        reason = f"rule '{rule.get('name') or '?'}': {why}"
        out_action = "upload"
        if action == "shortcut":
            out_action = "review"
            reason += "; shortcut action is not supported for local uploads"
        elif target_account is None:
            out_action = "review"
            reason += f"; unresolved target ({why})"
        elif known is not None and target_account not in known:
            out_action = "review"
            reason += f"; unknown target account '{target_account}' (not in accounts.yaml)"
        target_folder = _layout_folder(str(rule.get("target_folder") or ""),
                                       e.get("rel_parent"), e["local_path"], opts)
        rows.append({**base, "action": out_action,
                     "target_account": target_account or "",
                     "target_folder": target_folder,
                     "rule_name": rule.get("name") or "", "reason": reason})
    rows.sort(key=lambda r: (r["target_account"], r["target_folder"], r["local_path"]))
    summary = {"by_source": Counter(r["source_folder"] for r in rows)}
    return rows, summary


def write_local_plan(rows, summary, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"local_upload_plan_{when}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    md_path = os.path.join(output_dir, f"local_upload_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# Local Upload Plan (dry-run) - {when}\n\n")
        f.write("> DRY RUN ONLY. Nothing uploaded. Local originals stay put; "
                "folder structure is preserved under each destination.\n\n")
        f.write(f"- Upload rows: **{sum(1 for r in rows if r['action'] == 'upload')}**\n")
        f.write(f"- Review rows: {sum(1 for r in rows if r['action'] == 'review')}\n\n")
        targets = Counter((r["target_account"], r["target_folder"])
                            for r in rows if r["action"] == "upload")
        for (acct, folder), n in sorted(targets.items()):
            f.write(f"- `{acct}` `{folder}/`: {n} files\n")
        f.write("\nExecute: python3 -m src.local_upload --plan <csv> --execute --confirm\n")
        f.write("Undo:    python3 -m src.undo --log <ringo log> --execute --confirm\n")
    return csv_path, md_path


def _load_registry(args):
    cfg = {"accounts_path": "accounts.yaml"}
    if args.config and os.path.exists(args.config):
        import yaml
        with open(args.config, encoding="utf-8") as f:
            cfg.update(yaml.safe_load(f) or {})
    accounts_path = getattr(args, "accounts", None) or cfg.get("accounts_path") or "accounts.yaml"
    return load_routing_reg(accounts_path, args), accounts_path


def load_routing_reg(accounts_path, args):
    from .accounts import load_registry
    return load_registry(accounts_path=accounts_path, config_path=args.config)


def _rules_path(args):
    if getattr(args, "rules", None):
        return args.rules
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "routing.yaml")


def _plan_mode(args):
    if not args.input:
        print("No --input paths given (repeat --input for each file/folder).")
        return 2
    try:
        entries = scan_local_inputs(args.input)
    except FileNotFoundError as exc:
        print(str(exc))
        return 2
    if not entries:
        print("No files found under the input paths.")
        return 2
    rules_path = _rules_path(args)
    if not os.path.exists(rules_path):
        print(f"No routing rules at {rules_path}.")
        return 2
    rules = load_routing_rules(rules_path)
    overrides = load_routing_config(rules_path).get("overrides")
    registry, accounts_path = _load_registry(args)
    quotas = {}
    if not args.no_live_quota:
        from .routing import fetch_quotas
        quotas = fetch_quotas(list(registry), accounts_path, args.config)
    from .ringo_bridge import _load_upload_options
    rows, summary = build_local_plan(
        entries, rules, overrides=overrides, quotas=quotas,
        known_accounts=set(registry),
        target_folder_override=getattr(args, "target_folder", None),
        target_account_override=getattr(args, "target_account", None),
        options=_load_upload_options(args))
    csv_path, md_path = write_local_plan(rows, summary, args.output_dir)
    by_src = Counter(r["source_folder"] for r in rows)
    print("Sources: " + ", ".join(f"{k}={v}" for k, v in sorted(by_src.items())))
    print(f"Upload rows: {sum(1 for r in rows if r['action'] == 'upload')}, "
          f"review: {sum(1 for r in rows if r['action'] == 'review')}")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


def _execute_mode(args):
    from . import ringo_bridge

    ns = argparse.Namespace(
        plan=args.plan, log_dir=args.log_dir, config=args.config,
        accounts=args.accounts, execute=args.execute, confirm=args.confirm,
        limit=args.limit, dedupe_by_md5=args.dedupe_by_md5,
        workers=getattr(args, "workers", 4),
        compress=getattr(args, "compress", True),
        crf=getattr(args, "crf", 28), max_height=getattr(args, "max_height", 720),
        encoder=getattr(args, "encoder", "auto"),
        preset=getattr(args, "preset", "medium"),
        min_size_mb=getattr(args, "min_size_mb", 10),
        compress_workers=getattr(args, "compress_workers", 2),
        name_pattern=getattr(args, "name_pattern", "category-date"),
        enable_category=getattr(args, "enable_category", None),
        disable_category=getattr(args, "disable_category", None),
        skip_ext=getattr(args, "skip_ext", None),
        skip_cat_ext=getattr(args, "skip_cat_ext", None),
        by_year=getattr(args, "by_year", None),
        by_month=getattr(args, "by_month", None),
        storage_limit_pct=getattr(args, "storage_limit_pct", None),
        account_limit_pct=getattr(args, "account_limit_pct", None),
        max_run_gb=getattr(args, "max_run_gb", None),
        rules=getattr(args, "rules", None))
    return ringo_bridge._upload_cmd(ns)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local PC folder/file -> routed cloud upload")
    parser.add_argument("--input", action="append", help="PC file or folder (repeatable)")
    parser.add_argument("--plan", help="Local upload plan CSV (executor mode)")
    parser.add_argument("--output-dir", default="reports")
    parser.add_argument("--log-dir", default="logs")
    parser.add_argument("--rules")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--accounts")
    parser.add_argument("--no-live-quota", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--dedupe-by-md5", action="store_true")
    parser.add_argument("--target-folder",
                        help="Explicit Drive destination for ALL files (tree preserved under it)")
    parser.add_argument("--target-account",
                        help="Force uploads to this account (with --target-folder explicit destination)")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--compress", action=argparse.BooleanOptionalAction,
                        default=True)
    parser.add_argument("--crf", type=int, default=28)
    parser.add_argument("--max-height", type=int, default=720)
    parser.add_argument("--encoder", choices=["auto", "gpu", "cpu"],
                        default="auto")
    parser.add_argument("--preset", default="medium",
                        choices=["veryfast", "fast", "medium", "slow"])
    parser.add_argument("--min-size-mb", type=float, default=10)
    parser.add_argument("--compress-workers", type=int, default=2)
    parser.add_argument("--name-pattern", choices=["original", "date",
                                                   "category-date", "sequential"],
                        default="category-date")
    from .ringo_bridge import _add_upload_option_args
    _add_upload_option_args(parser)
    args = parser.parse_args(argv)
    if args.plan or args.execute:
        return _execute_mode(args)
    return _plan_mode(args)


if __name__ == "__main__":
    raise SystemExit(main())
