"""Phase 2: rule-based routing plan (dry-run, offline from inventory caches).

Reads the latest inventory cache per account and applies routing.yaml
rules:

    - name: videos_to_largest
      target_account: largest_free   # or a named account
      target_folder: "02_Videos"
      action: copy                   # copy | move | shortcut
      categories: [02_Videos]        # any matcher may be used; all present must match

Matcher fields: source_account, ringo_categories (explicit field or the
file's immediate parent folder), source_folders (any path segment),
topics (top-level folder), categories (type category from rules.yaml),
extensions, mime_prefixes, path_contains. First matching rule wins.

Google-native files (Docs/Sheets/...) cannot be byte-copied across
accounts, so copy/move rows for them become review rows flagged
needs_export=true. Shortcuts are allowed. Nothing here touches Drive
except optional read-only quota lookups for largest_free resolution
and the projected-quota summary (--no-live-quota disables those).
"""
import argparse
import csv
import glob
import json
import os
from collections import Counter, defaultdict
from datetime import date

from .classify import FOLDER_MIME
from .inventory import _human_size

SPECIAL_FREE = {"largest_free", "most_free", "auto"}


def _int(v):
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def load_routing_rules(path):
    """routing.yaml -> list of rule dicts, in file order."""
    import yaml

    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    rules = data.get("rules") if isinstance(data, dict) else data
    rules = rules or []
    for rule in rules:
        if not rule.get("target_folder"):
            raise ValueError(f"Routing rule '{rule.get('name')}' has no target_folder")
    return rules


def load_routing_config(path):
    """routing.yaml -> {rules, overrides, upload_options} (missing = empty)."""
    import os

    if not path or not os.path.exists(path):
        return {"rules": [], "overrides": [], "upload_options": {}}
    import yaml

    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if isinstance(data, list):
        return {"rules": data, "overrides": [], "upload_options": {}}
    return {"rules": data.get("rules") or [],
            "overrides": data.get("overrides") or [],
            "upload_options": data.get("upload_options") or {}}


def save_routing_config(path, rules, overrides, upload_options=None):
    """Rewrite routing.yaml with rules + per-folder overrides.

    Existing upload_options are preserved unless explicitly passed.
    Note: YAML comments in the previous file are not preserved.
    """
    import yaml

    if upload_options is None:
        upload_options = load_routing_config(path).get("upload_options") or {}
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump({"rules": rules, "overrides": overrides,
                        "upload_options": upload_options}, f, sort_keys=False)


def source_folder_keys(row, source_keys=None):
    """Folder identifiers an override can match for this row.

    Covers every source kind uniformly: Drive top-level folder, Ringo
    category (immediate parent), first path segment, and full parent
    path (for nested local folders like "Vacation/2024").
    """
    if source_keys:
        return [str(k) for k in source_keys]
    keys = []
    top = row.get("top_level")
    if top:
        keys.append(str(top))
    cat = infer_ringo_category(row)
    if cat:
        keys.append(str(cat))
    parts = [p for p in str(row.get("path") or "").split("/") if p]
    if parts:
        keys.append(parts[0])
    if len(parts) > 1:
        keys.append("/".join(parts[:-1]))
    seen, out = set(), []
    for k in keys:
        if k.lower() not in seen:
            seen.add(k.lower())
            out.append(k)
    return out


def find_override(row, overrides, source_keys=None):
    """First per-folder override matching this row, as a rule-like dict."""
    if not overrides:
        return None
    keys = {k.lower() for k in source_folder_keys(row, source_keys)}
    for override in overrides:
        folder = (override.get("folder") or override.get("source_folder")
                  or override.get("match") or "")
        if str(folder).strip().lower() in keys:
            rule = dict(override)
            rule.setdefault("name", f"override:{folder}")
            return rule
    return None


def free_bytes(quota):
    """Free bytes from a quota dict/int, or None if unknown."""
    if quota is None:
        return None
    if isinstance(quota, (int, float)):
        return int(quota)
    if isinstance(quota, dict):
        if quota.get("free") is not None:
            return _int(quota.get("free"))
        if quota.get("limit") is not None and quota.get("usage") is not None:
            return _int(quota.get("limit")) - _int(quota.get("usage"))
    return None


def resolve_target_account(rule, quotas):
    """(account_or_None, reason). Supports largest_free/most_free/auto."""
    target = str(rule.get("target_account") or "").strip()
    if target.lower() in SPECIAL_FREE:
        best, best_free = None, None
        for account, quota in (quotas or {}).items():
            free = free_bytes(quota)
            if free is not None and (best_free is None or free > best_free):
                best, best_free = account, free
        if best is None:
            return None, "target_account=largest_free but no account quotas known"
        return best, f"largest free quota ({_human_size(best_free)} free)"
    if not target:
        return None, "rule has no target_account"
    return target, "explicit target_account"


def infer_ringo_category(row):
    if row.get("ringo_category"):
        return row["ringo_category"]
    path = row.get("path") or ""
    parts = [p for p in path.split("/") if p]
    return parts[-2] if len(parts) >= 2 else ""


def _match_list(value, candidates, case_insensitive=True):
    if value is None:
        return True
    wanted = [str(v) for v in value]
    if case_insensitive:
        wanted = [v.lower() for v in wanted]
        candidates = [str(c).lower() for c in candidates]
    return any(w in candidates for w in wanted)


def rule_matches(row, rule):
    """All matcher fields present on the rule must match (OR within a list)."""
    path = row.get("path") or row.get("name") or ""
    segments = [s for s in path.split("/") if s]
    name = row.get("name") or (segments[-1] if segments else "")
    if rule.get("source_account"):
        if str(row.get("account_id") or "") != str(rule["source_account"]):
            return False
    if rule.get("ringo_categories") is not None:
        if infer_ringo_category(row).lower() not in {
                str(v).lower() for v in rule["ringo_categories"]}:
            return False
    if rule.get("source_folders") is not None:
        if not _match_list(rule["source_folders"], segments):
            return False
    if rule.get("topics") is not None:
        top = row.get("top_level") or (segments[0] if len(segments) > 1 else "(root)")
        if not _match_list(rule["topics"], [top]):
            return False
    if rule.get("categories") is not None:
        if not _match_list(rule["categories"], [row.get("category") or ""]):
            return False
    if rule.get("extensions") is not None:
        ext = os.path.splitext(name)[1].lower()
        wanted = {e.lower() if str(e).startswith(".") else "." + str(e).lower()
                  for e in rule["extensions"]}
        if ext not in wanted:
            return False
    if rule.get("mime_prefixes") is not None:
        mime = row.get("mimeType") or ""
        if not any(mime.startswith(str(p)) for p in rule["mime_prefixes"]):
            return False
    if rule.get("path_contains") is not None:
        needles = rule["path_contains"]
        if isinstance(needles, str):
            needles = [needles]
        if not any(str(n).lower() in path.lower() for n in needles):
            return False
    return True


def build_transfer_plan(files_by_account, rules, quotas=None, known_accounts=None,
                        categories=None, overrides=None):
    """Returns (rows, summary). files_by_account: {account: enriched rows}.

    Per-folder overrides (routing.yaml `overrides:`) win over rules.
    """
    from .classify import classify_file

    quotas = quotas or {}
    known = set(known_accounts) if known_accounts is not None else None
    rows = []
    unmatched = 0
    for src_account, files in files_by_account.items():
        for row in files:
            if row.get("mimeType") == FOLDER_MIME:
                continue
            if row.get("is_owned") is False:
                continue
            r = dict(row)
            r.setdefault("account_id", src_account)
            if not r.get("category") and categories:
                r["category"] = classify_file(r, categories)
            rule = find_override(r, overrides) or next(
                (x for x in rules if rule_matches(r, x)), None)
            if rule is None:
                unmatched += 1
                continue
            size = r.get("size_int", r.get("size"))
            mime = r.get("mimeType") or ""
            is_native = mime.startswith("application/vnd.google-apps.")
            action = str(rule.get("action") or "copy").strip().lower()
            target_account, target_reason = resolve_target_account(rule, quotas)
            reason = f"rule '{rule.get('name') or '?'}': {target_reason}"
            out_action = action
            needs_export = bool(is_native and action in ("copy", "move"))
            if target_account is None:
                out_action = "review"
                reason += f"; unresolved target ({target_reason})"
            elif known is not None and target_account not in known:
                out_action = "review"
                reason += f"; unknown target account '{target_account}' (not in accounts.yaml)"
            elif needs_export:
                out_action = "review"
                reason += "; Google-native file needs export/import, not byte-copied"
            elif action == "shortcut" and target_account == src_account:
                out_action = "review"
                reason += "; shortcut within the same account is pointless"
            rows.append({
                "src_account": src_account,
                "file_id": r.get("id") or "",
                "file_name": r.get("name") or "",
                "current_path": r.get("path") or r.get("name") or "",
                "category": r.get("category") or "",
                "top_level": r.get("top_level") or "",
                "ringo_category": infer_ringo_category(r),
                "size_bytes": _int(size),
                "md5Checksum": r.get("md5Checksum") or "",
                "mimeType": mime,
                "action": out_action,
                "target_account": target_account or "",
                "target_folder": rule.get("target_folder") or "",
                "needs_export": "true" if needs_export else "false",
                "rule_name": rule.get("name") or "",
                "reason": reason,
            })
    rows.sort(key=lambda x: (x["target_account"], x["target_folder"],
                             x["action"], x["current_path"].lower()))
    summary = {
        "unmatched": unmatched,
        "by_target": Counter((r["target_account"], r["action"]) for r in rows),
        "projected": _projected_quota(rows, quotas),
    }
    return rows, summary


def _projected_quota(rows, quotas):
    """Per target account: incoming copy/move bytes minus outgoing moves."""
    incoming = Counter()
    outgoing = Counter()
    for r in rows:
        if r["action"] not in ("copy", "move"):
            continue
        size = _int(r.get("size_bytes"))
        if r["target_account"]:
            incoming[r["target_account"]] += size
        if r["action"] == "move" and r["src_account"] != r["target_account"]:
            outgoing[r["src_account"]] += size
    projected = {}
    for account in set(incoming) | set(outgoing) | set(quotas or {}):
        quota = (quotas or {}).get(account)
        usage = _int(quota.get("usage")) if isinstance(quota, dict) else None
        limit = _int(quota.get("limit")) if isinstance(quota, dict) else None
        delta = incoming.get(account, 0) - outgoing.get(account, 0)
        projected[account] = {
            "incoming_bytes": incoming.get(account, 0),
            "outgoing_move_bytes": outgoing.get(account, 0),
            "usage": usage, "limit": limit,
            "projected_usage": (usage + delta) if usage is not None else None,
        }
    return projected


def write_plan(rows, summary, quotas, output_dir, when=None):
    when = when or date.today().isoformat()
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, f"transfer_plan_{when}.csv")
    fields = ["src_account", "file_id", "file_name", "current_path", "category",
              "top_level", "ringo_category", "size_bytes", "md5Checksum", "mimeType",
              "action", "target_account", "target_folder", "needs_export",
              "rule_name", "reason"]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    lines = [
        f"# Routing / Transfer Plan (dry-run) - {when}", "",
        "> DRY RUN ONLY. Nothing copied, moved, or trashed. Review/edit the CSV,",
        "> then execute with: python3 -m src.transfers --plan <this csv> --execute --confirm", "",
        f"- Actionable rows: **{sum(1 for r in rows if r['action'] != 'review')}**",
        f"- Review rows (Google-native / unresolved): {sum(1 for r in rows if r['action'] == 'review')}",
        f"- Files matching no rule (not in plan): {summary['unmatched']}", "",
        "## Projected quota after transfers", "",
    ]
    projected = summary.get("projected") or {}
    if projected and any(p.get("usage") is not None for p in projected.values()):
        lines += ["| Account | Current usage | Incoming | Projected usage | Limit |", "|---|---|---|---|---|"]
        for account in sorted(projected):
            p = projected[account]
            lines.append(
                f"| {account} | {_human_size(p['usage'] or 0)} | "
                f"{_human_size(p['incoming_bytes'])} | "
                + (_human_size(p["projected_usage"]) if p["projected_usage"] is not None else "?")
                + f" | {_human_size(p['limit'] or 0) if p['limit'] else '?'} |"
            )
    else:
        lines.append("- Quotas unknown (offline run): projection unavailable. "
                     "Re-run without --no-live-quota, or check quotas in the GUI.")
    lines += ["", "## Rows by target", ""]
    for (account, action), n in sorted(summary["by_target"].items()):
        byts = sum(r["size_bytes"] for r in rows
                   if (r["target_account"], r["action"]) == (account, action))
        lines.append(f"- `{account}` {action}: {n} files, {_human_size(byts)}")
    lines += ["", "Full row list is in the CSV. Delete rows (or set action=skip/review) to veto.", ""]
    md_path = os.path.join(output_dir, f"transfer_plan_{when}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return csv_path, md_path


def _latest_inventory(account, inventory_dir):
    hits = sorted(glob.glob(os.path.join(inventory_dir, account, "inventory_*.json")))
    if not hits and account == "main":
        hits = sorted(glob.glob(os.path.join(inventory_dir, "inventory_*.json")))
    return hits[-1] if hits else None


def fetch_quotas(accounts, accounts_path, config_path):
    """Read-only quota lookup per account; accounts without a token are skipped."""
    from .auth import READONLY_SCOPE, get_service_for_account
    from .inventory import fetch_about

    quotas = {}
    for account in accounts:
        try:
            from .accounts import load_registry, resolve_paths

            registry = load_registry(accounts_path=accounts_path, config_path=config_path)
            _, token_path = resolve_paths(account, registry)
            if not os.path.exists(token_path):
                continue
            service = get_service_for_account(
                account, scopes=[READONLY_SCOPE],
                accounts_path=accounts_path, config_path=config_path)
            _email, quota = fetch_about(service)
            if quota:
                quotas[account] = quota
        except Exception as exc:  # noqa: BLE001 - quota is best-effort
            print(f"  quota for {account} unavailable: {exc}")
    return quotas


def main(argv=None):
    parser = argparse.ArgumentParser(description="Routing/transfer plan (dry-run, offline)")
    parser.add_argument("--account", action="append",
                        help="Account to scan (repeatable; default: all registered)")
    parser.add_argument("--move-folder", help="Manual move: top-level folder to redistribute")
    parser.add_argument("--from-account", help="Manual move: source account")
    parser.add_argument("--to-account", help="Manual move: target account (or largest_free)")
    parser.add_argument("--move-action", default="move", choices=["copy", "move", "shortcut"],
                        help="Manual move action (default: move)")
    parser.add_argument("--rules", help="routing.yaml path (default: project routing.yaml)")
    parser.add_argument("--output-dir", default="reports")
    parser.add_argument("--inventory-dir", default="reports",
                        help="Base dir holding <account>/inventory_*.json caches")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--accounts", help="Account registry path (default: config accounts_path)")
    parser.add_argument("--no-live-quota", action="store_true",
                        help="Do not contact Drive for quotas (offline)")
    args = parser.parse_args(argv)

    from .accounts import UnknownAccountError, load_registry
    from .classify import load_rules

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg_accounts = "accounts.yaml"
    if os.path.exists(args.config):
        import yaml

        with open(args.config, encoding="utf-8") as f:
            cfg_accounts = (yaml.safe_load(f) or {}).get("accounts_path") or cfg_accounts
    accounts_path = args.accounts or cfg_accounts
    registry = load_registry(accounts_path=accounts_path, config_path=args.config)
    if args.move_folder and not (args.from_account and args.to_account):
        print("--move-folder requires both --from-account and --to-account.")
        return 2
    accounts = args.account or ([args.from_account] if args.move_folder else list(registry))
    for account in accounts:
        if account not in registry:
            print(f"Unknown account '{account}'. Known: {', '.join(registry) or '(none)'}")
            return 2

    rules_path = args.rules or os.path.join(root, "routing.yaml")
    if not os.path.exists(rules_path):
        print(f"No routing rules at {rules_path} (see routing.yaml).")
        return 2
    rules = load_routing_rules(rules_path)
    overrides = [] if args.move_folder else load_routing_config(rules_path).get("overrides") or []
    if args.move_folder:
        rules = [{
            "name": "manual_folder_move",
            "source_account": args.from_account,
            "target_account": args.to_account,
            "target_folder": args.move_folder,
            "action": args.move_action,
            "topics": [args.move_folder],
        }] + rules
    try:
        categories = load_rules(os.path.join(root, "rules.yaml"))
    except Exception:
        categories = None

    files_by_account = {}
    for account in accounts:
        inv = _latest_inventory(account, args.inventory_dir)
        if not inv:
            print(f"  {account}: no inventory cache under {args.inventory_dir} (skipped)")
            continue
        with open(inv, encoding="utf-8") as f:
            data = json.load(f)
        files_by_account[account] = data["files"] if isinstance(data, dict) else data
        print(f"  {account}: {len(files_by_account[account])} entries from {inv}")
    if not files_by_account:
        print("No inventory caches found. Run an audit per account first.")
        return 2

    quota_accounts = list(registry) if args.move_folder else list(files_by_account)
    quotas = {} if args.no_live_quota else fetch_quotas(
        quota_accounts, accounts_path, args.config)
    rows, summary = build_transfer_plan(
        files_by_account, rules, quotas=quotas,
        known_accounts=set(registry), categories=categories, overrides=overrides)
    csv_path, md_path = write_plan(rows, summary, quotas, args.output_dir)
    actionable = [r for r in rows if r["action"] != "review"]
    print(f"\nTransfer plan: {len(actionable)} actionable rows, "
          f"{len(rows) - len(actionable)} review, {summary['unmatched']} unmatched")
    for account, p in sorted(summary["projected"].items()):
        if p.get("projected_usage") is not None:
            print(f"  {account}: projected usage {_human_size(p['projected_usage'])} "
                  f"(incoming {_human_size(p['incoming_bytes'])})")
    print(f"CSV: {csv_path}\nMD:  {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
