# Drive Organizer

Organize a messy Google Drive (1k-10k files) by file type first,
topic later - safely, in gated phases. **Phase 1 is read-only:
nothing is moved, renamed, or deleted.**

See `PLAN.md` for the full plan and safety model.

## Status

- [x] Phase 0+1 built: OAuth auth + read-only inventory/audit
- [x] First live audit done (24,276 files / 39.4 GB — see `reports/`)
- [x] Phase 2 dry-run plan built: venv purge (`reports/venv_purge_plan_*.csv`)
- [x] Phase 3a executed 2026-12-18: venv purge — 288 subtrees / 12,687 files trashed
      (`logs/apply_20261218_154842.jsonl`)
- [x] Phase 3b executed 2026-12-18: duplicate projects — 11 subtrees / 3,569 files trashed
      (`logs/apply_20261218_204618.jsonl` + `logs/apply_20261218_204559.jsonl` for root DudeTzy)
- [x] Tier B site-packages executed 2026-12-19: 2 subtrees / 2,776 files trashed
      (`logs/apply_20261219_103251.jsonl`)
- [x] Loose-root type sort executed 2026-12-19: 139 owned loose files moved into
      type folders (`logs/apply_20261219_115236.jsonl`). Note: earlier audits missed
      these because Drive lists real root parent as a folder ID, not literal 'root';
      root detection fixed in `inventory._is_root_loose`. The other 140 root-level
      items are shared-with-you (65 owners, parents omitted) and are ignored per owner rule.
- [x] Exact duplicates executed 2026-12-19: 1,836 files trashed across 1,139 groups
      (`logs/apply_20261219_104715.jsonl` 198 + `logs/apply_20261219_110102.jsonl` 1,638)
      **Drive now 4,169 owned files (was 11,191 owned / 24,276 total listed), 682 folders.**
      Restore any run within ~30 days: `python3 -m src.undo --log logs/apply_<timestamp>.jsonl --execute --confirm`
- [x] Topic organizing (v2) executed 2026-12-19: 88 top-level folders moved into
      Coding_Projects/, Ringo_Projects/, School/, Media_Assets/, Personal/,
      Downloads_Archives/ (`logs/apply_20261219_113233.jsonl`, undo moves back to root).
      Root now: 6 topic folders + Files_by_Type/ (review folders cleaned 2026-12-19: 5 empty trashed, 5 grouped; type folders tucked + unsorted distributed same day, `logs/apply_20261219_121159.jsonl` + `logs/apply_20261219_121239.jsonl`). Owned files: 4,172, 0 loose at root.
- [x] Empty-folder sweep executed 2026-12-19: 55 empty husks trashed (`logs/apply_20261219_120925.jsonl`); 40 `.git`-internal empties left review-only in `reports/empty_sweep_plan_2026-12-19.csv`.
- [x] Drive Manager Phase 0+1 built 2026-12-20 (Linux Mint): multi-account core
      (`accounts.yaml` registry, `--account` on inventory/apply/undo, per-account
      `reports/<account>/` + `logs/<account>/`, `account_id` on rows) and a Tkinter
      GUI (`drive_manager_gui.py`) with quota cards, audit/plan/execute/undo via
      cancellable subprocesses, plus a desktop shortcut (see below).
- [x] Drive Manager Phase 2 built 2026-12-20: rule-based routing (`routing.yaml` +
      `src/routing.py` dry-run planner with projected quotas, incl. `largest_free`
      targeting) and cross-account transfer executor (`src/transfers.py`: download →
      upload → size/md5 verify → trash source on move; same-account copy/move and
      shortcuts native; Google-native flagged review/ export). GUI gains
      Generate/Execute routing plan; transfer logs undo via `src.undo`.
- [x] Drive Manager Phase 3 built 2026-12-20: Ringo bridge (`src/ringo_bridge.py`)
      replaces `drive_sync.py` — Ringo `organize.py` runs unchanged as a
      subprocess (GUI Ringo tab, incl. organize+plan one-flow), its
      `sorted*/<Category>/` output is planned against `routing.yaml`
      `ringo_categories` and uploaded idempotently to the routed
      account/folder with an undo log (only files created by the run).
- [x] Drive Manager Phase 4 built 2026-12-20: monthly audit reminder
      (`audit_reminder_days` in `config.yaml`, GUI last-audit label) + one-click
      Audit ALL accounts; new-top-folder delta plans (`src/delta.py`, only
      folders new since the previous audit); shared-folder shortcut mirrors
      into topics (`src/shortcuts.py`); manual cross-account folder moves via
      routing (`--move-folder/--from-account/--to-account`); Linux packaging
      script (`packaging/build_linux.sh`, PyInstaller bundle or source tarball).

## Setup (one-time, ~10 minutes)

1. Install dependencies:

   ```bash
   python3 -m pip install -r requirements.txt   # or a .venv on fresh Mint installs
   ```

2. On Linux Mint/Debian, Tkinter (GUI only) is a system package:
   `sudo apt install python3-tk` — the CLI works without it.
3. Create Google credentials:

   - https://console.cloud.google.com/ -> create project `drive-organizer`
   - APIs & Services -> Library -> enable **Google Drive API**
   - APIs & Services -> OAuth consent screen: External, add yourself as Test user
   - APIs & Services -> Credentials -> OAuth client ID -> **Desktop app**
   - Download JSON, save as `credentials.json` in this folder.
     It is gitignored - never commit or share it.

## GUI + desktop shortcut (Linux)

```bash
./install_desktop_shortcut.sh   # adds "Drive Manager" to Desktop + app menu
python3 drive_manager_gui.py    # or double-click the shortcut
```

The GUI picks an account (from `accounts.yaml`), shows its quota, and runs
audit → plan → preview → execute → undo as cancellable subprocesses with
streamed output. Accounts are per-account: reports land in
`reports/<account>/`, undo logs in `logs/<account>/`. Add more accounts
in the GUI, or by hand in `accounts.yaml`, then run one audit per account
to authorize it in the browser. **Account settings...** renames an account,
edits its label/credential/token paths, or deletes it from the registry
(files on disk are kept). **Generate ALL plans** / **Execute ALL plans...**
run every plan type sequentially in one go (execute still asks once, lists
every plan, and each plan re-verifies its rows live). The Plan tab also has
**Generate routing plan** / **Execute routing plan...** for the cross-account
`routing.yaml` rules (see `src/routing.py` / `src/transfers.py`); the planner
prints projected quota per account, and transfers verify size/md5 before a
move trashes its source. The header also has **Audit ALL accounts** (one-click
monthly audit) with a last-audit reminder label, and the plan list includes
*New top-level folders (delta)* and *Shared-folder shortcuts*. Manual
one-off redistribution from the CLI:
`python3 -m src.routing --move-folder Media --from-account main --to-account alt --move-action move`.
The **Routing tab** edits per-folder overrides (any source folder — Drive
top-level, PC input folder/subfolder, or Ringo category — pinned to an
account + destination folder, saved into `routing.yaml`) and plans local
PC → cloud uploads from chosen files/folders (copy, tree preserved,
unmatched → review). Ringo Organizer's GUI also has a **Save to Drive
Manager...** button that plans + uploads its sorted output through this
bridge (manual confirm, streamed log). The Ringo unified app's Classify tab
(the desktop shortcut entry point) has a **Drive Manager account** dropdown
in its Drive row, and Drive Manager's Ringo tab has the same picker: choose
a specific account and the whole sorted folder goes there (category
destination folders still apply inside it) — no per‑category routing setup
needed. Its “Connect Drive…” now opens Drive Manager for authorization
instead of the old `drive_sync.py` flow.

## Run the read-only audit

```bash
python3 -m src.inventory                    # legacy single-account (reports/)
python3 -m src.inventory --account main     # per-account (reports/main/)
```

First run opens a browser once for read-only approval; later runs reuse
`token.json`. Smoke-test with only the first 100 entries:

```bash
python3 -m src.inventory --limit 100
```

Reports land in `reports/`:

| File | Contents |
|---|---|
| `inventory_<date>.md` | Human summary: totals, loose root files, largest folders |
| `inventory_<date>.csv` | Every file with path + type category |
| `inventory_<date>.json` | Cache for later phases (contains your file names - gitignored) |
| `duplicates_<date>.csv` | Exact/probable duplicate groups (report only) |
| `folder_merges_<date>.csv` | Similar-folder pairs that might be worth combining, with reasons |

## Offline mode (no credentials needed)

Re-generate reports from a cached inventory JSON, or test the pipeline:

```bash
python3 -m src.inventory --input-json path/to/cache.json
python3 -m unittest discover -s tests -v
```

## Configuration

- `rules.yaml` - file-type -> folder mapping (order matters, first match wins).
  Edit buckets/extensions here; no code changes needed.
- `config.yaml` - credentials paths, page size, excluded folder names.
  Add folders that are already perfect to `exclude_folder_names` to leave
  them out of merge analysis.
- `accounts.yaml` - account name -> credential/token paths (Phase 0).
  `--account <name>` on inventory/apply/undo selects one; without it the
  legacy single-account paths apply.

## Design notes

- `src/classify.py` is a pure `file -> category` function driven by
  `rules.yaml`. Topic organizing (v2: Finance, Work, ...) will plug into
  the same interface as keyword rules - callers will not change.
- `src/folders.py` flags similar folders by normalized name + content
  overlap (dominant type, extensions, filename vocabulary) and groups
  them (e.g. `Work` + `Work Files` + `WORK OLD`). Report only - you decide.
- Scopes are staged: `drive.readonly` for audit/plan, full `drive` scope
  only for the future apply/undo phases.
