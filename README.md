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
      Restore any run within ~30 days: `python -m src.undo --log logs\apply_<timestamp>.jsonl --execute --confirm`
- [x] Topic organizing (v2) executed 2026-12-19: 88 top-level folders moved into
      Coding_Projects/, Ringo_Projects/, School/, Media_Assets/, Personal/,
      Downloads_Archives/ (`logs/apply_20261219_113233.jsonl`, undo moves back to root).
      Root now: 6 topic folders + Files_by_Type/ (review folders cleaned 2026-12-19: 5 empty trashed, 5 grouped; type folders tucked + unsorted distributed same day, `logs/apply_20261219_121159.jsonl` + `logs/apply_20261219_121239.jsonl`). Owned files: 4,172, 0 loose at root.
- [x] Empty-folder sweep executed 2026-12-19: 55 empty husks trashed (`logs/apply_20261219_120925.jsonl`); 40 `.git`-internal empties left review-only in `reports/empty_sweep_plan_2026-12-19.csv`.

## Setup (one-time, ~10 minutes)

1. Install dependencies:

   ```powershell
   pip install -r requirements.txt
   ```

2. Create Google credentials:

   - https://console.cloud.google.com/ -> create project `drive-organizer`
   - APIs & Services -> Library -> enable **Google Drive API**
   - APIs & Services -> OAuth consent screen: External, add yourself as Test user
   - APIs & Services -> Credentials -> OAuth client ID -> **Desktop app**
   - Download JSON, save as `credentials.json` in this folder.
     It is gitignored - never commit or share it.

## Run the read-only audit

```powershell
python -m src.inventory
```

First run opens a browser once for read-only approval; later runs reuse
`token.json`. Smoke-test with only the first 100 entries:

```powershell
python -m src.inventory --limit 100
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

```powershell
python -m src.inventory --input-json path\to\cache.json
python -m unittest discover -s tests -v
```

## Configuration

- `rules.yaml` - file-type -> folder mapping (order matters, first match wins).
  Edit buckets/extensions here; no code changes needed.
- `config.yaml` - credentials paths, page size, excluded folder names.
  Add folders that are already perfect to `exclude_folder_names` to leave
  them out of merge analysis.

## Design notes

- `src/classify.py` is a pure `file -> category` function driven by
  `rules.yaml`. Topic organizing (v2: Finance, Work, ...) will plug into
  the same interface as keyword rules - callers will not change.
- `src/folders.py` flags similar folders by normalized name + content
  overlap (dominant type, extensions, filename vocabulary) and groups
  them (e.g. `Work` + `Work Files` + `WORK OLD`). Report only - you decide.
- Scopes are staged: `drive.readonly` for audit/plan, full `drive` scope
  only for the future apply/undo phases.
