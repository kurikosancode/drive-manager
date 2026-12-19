# Google Drive Organizer — Plan

Status: **Cleanup + topic organizing complete 2026-12-19 — venv purge, duplicate projects, Tier B site-packages (2,776), exact duplicates (1,836), then 88 top-level folders moved into 6 topic folders (Coding_Projects, Ringo_Projects, School, Media_Assets, Personal, Downloads_Archives). Owned files: 11,191 → 4,171; top-level now 6 topics + Files_by_Type, 0 owned loose files at root (139 moved 2026-12-19 after root-ID detection fix; review folders cleaned and type folders tucked same day). All changes recoverable via undo logs in logs/ (~30 days for trashed items).**
Decisions locked (2026-12-18):
- Access: Google Drive API + OAuth (Python)
- Organizing logic: File type / extension (MIME type primary, extension fallback)
- Safety: Dry-run first, explicit approval before any move
- Scale: 1k–10k files, some folders already exist
- Duplicates: Detect + report in v1, rename-suffix proposals, **no auto-delete**
- Future: topic-based organizing in v2 (classifier is a pluggable rule engine)
- Existing folders are assumed mostly intentional; the audit flags similar
  folders as **merge candidates** (report-only) for you to combine or keep

---

## 1. Proposed top-level structure (v1)

Created only on Apply, never during audit/dry-run:

```
My Drive/
├── 01_Photos_Images/      jpg jpeg png gif webp heic svg raw …
├── 02_Videos/             mp4 mov mkv avi webm …
├── 03_Audio_Music/        mp3 wav flac ogg m4a …
├── 04_Documents_PDFs/     pdf doc docx txt rtf odt epub …
├── Google_Docs/           native Google Docs (keep native format)
├── 05_Spreadsheets/       xls xlsx csv ods + Google Sheets
├── 06_Presentations/      ppt pptx odp + Google Slides
├── 07_Archives/           zip rar 7z tar gz iso dmg …
├── 08_Code_Data/          py js ts json xml yaml zip-code csv-data …
├── 09_Installers/         exe msi dmg pkg apk …
└── 10_Other_Unsorted/     anything unmatched — for manual review
```

Rules live in an editable `rules.yaml` (MIME patterns first, extensions second),
so the taxonomy can be tweaked after seeing the audit without touching code.

Future layer (v2, planned): topic-based organizing (e.g. Finance, Work,
Personal) via keyword/name rules in `rules.yaml` feeding the same
`classify_file()` interface — plus optional year/month subfolders.
Type-first is reliable now; topics need the Phase 1 inventory to learn from.

## 2. Architecture

```
drive_organizer/
├── PLAN.md
├── README.md
├── requirements.txt        # google-api-python-client, google-auth[-oauthlib], pyyaml
├── .gitignore              # credentials.json, token.json, reports/, logs/, .venv/
├── config.yaml             # scopes, scope=root-only|all, exclude folder names/IDs
├── rules.yaml              # MIME/extension → target folder
├── src/
│   ├── auth.py             # OAuth desktop flow, token refresh, scope switching
│   ├── inventory.py        # Phase 1: READ-ONLY audit
│   ├── classify.py         # file → category (shared by all phases)
│   ├── duplicates.py       # exact-duplicate detection for report
│   ├── plan.py             # Phase 2: dry-run move plan (CSV)
│   ├── apply.py            # Phase 3: execute approved moves + write undo log
│   └── undo.py             # reverse an apply run from its log
├── reports/  (generated, gitignored)
│   ├── inventory_<date>.csv/.md
│   ├── duplicates_<date>.csv
│   └── dry_run_plan_<date>.csv
└── logs/
    └── apply_<timestamp>.jsonl   # undo manifest: fileId, from→to parent, old→new name
```

Stack: Python 3.11+, `google-api-python-client`, `google-auth-oauthlib`.
No third-party Drive access, no rclone needed since API was chosen.

## 3. Phases

### Phase 0 — Setup (one-time, ~10 min, manual by you)
1. Google Cloud Console → create project `drive-organizer`
2. Enable **Google Drive API**
3. OAuth consent screen (External is fine; add yourself as test user if needed)
4. Credentials → OAuth client ID (Desktop app) → download `credentials.json`
   into project root. **Never commit it** (`.gitignore` covers it).
5. `pip install -r requirements.txt`

Auth scopes, deliberately staged:
- Audit/plan: `https://www.googleapis.com/auth/drive.readonly`
- Apply/undo only: add `https://www.googleapis.com/auth/drive` (needed because
  `drive.file` doesn't cover files your app didn't create)
- Token cached in `token.json`; re-auth prompt only when scope expands.

### Phase 1 — Read-only audit (no moves, no writes to Drive)
`inventory.py` paginates `files.list` (pageSize 1000, fields: id, name, mimeType,
size, md5Checksum, createdTime, modifiedTime, parents, trashed, owners, shared).

Output `inventory_<date>.md` + CSV with:
- Totals: file count, total size, by category, by top-level folder
- Loose files in root (primary v1 target) vs. files already in folders
- Empty folders, deeply nested / dump folders (e.g. "New folder", "Untitled")
- `.trashed` items counted separately (excluded from all moves)
- Shared-with-me / Shared Drive items flagged and **excluded** (v1 = My Drive only)
- Google-native files (Docs/Sheets/Slides) counted separately — no md5 available

Also reports **folder merge candidates**: similar folders (normalized-name
match and/or content overlap — same dominant type, extensions, filename
vocabulary), grouped so related folders can be combined into one bigger
folder if you want. Report-only; existing folders are otherwise untouched.

Gate: **you review this report** and confirm taxonomy + scope before Phase 2.

### Phase 2 — Dry-run plan (still no writes to Drive)
`plan.py` + `duplicates.py` produce `dry_run_plan_<date>.csv`, one row per proposed action:

```
file_id, current_name, current_path, category, proposed_path,
proposed_name, action (move|rename|none|skip), reason
```

Duplicate logic (report-only in v1):
- Exact: same `md5Checksum` + size → group, propose keeping oldest, suffix others
  (`name (1).ext`, `name - copy.ext` patterns detected and normalized in proposal)
- Probable: same name+size, different/no md5 (Google-native) → flagged "verify manually"
- Nothing deleted, nothing renamed yet — proposals only.

Default scope: **loose root files only.** Files already inside a folder are
reported as `skip` with reason "already organized" unless you opt into
`--scope all` in `config.yaml` after seeing Phase 1 numbers.

Gate: **you review/edit the CSV** (delete rows to veto a move) and approve.

### Phase 3 — Apply (only on approved plan)
`apply.py`:
1. Re-reads the approved CSV; creates target folders if missing
2. Moves via `files.update(addParents=…, removeParents=…)` in batches,
   with exponential backoff on 403/429 (Drive quota)
3. Writes `logs/apply_<ts>.jsonl` for **every** action before/after it runs
4. Idempotent: re-running skips files already at their target

### Phase 4 — Verify + Undo
- Post-run inventory re-count: file count + total size before must equal after
- Spot-check list (first 20 moves) for manual confirmation in Drive UI
- `undo.py --log logs/apply_<ts>.jsonl` moves every file back to its original
  parent and restores original names

### Phase 5 — (later, separate approval) Cleanup
- Delete exact duplicates (to Trash, recoverable 30 days — never permanent)
- Empty-folder removal, name normalization (`2026-01-15_description.ext`)
- Date subfolders (`Photos/2025/`) or topic rules, based on Phase 1 data

## 4. Safety guarantees

| Risk | Mitigation |
|---|---|
| Script moves wrong files | Read-only first; dry-run CSV is the contract; nothing moves unlisted |
| Can't undo a bad run | JSONL undo log per file; `undo.py` tested on first small batch |
| API quota / 10k files | Pagination, batched requests, backoff, resumable inventory (cache file IDs) |
| Shared files break | v1 scope = My Drive only, owned-by-me or root-owned; shared excluded + flagged |
| Accidental delete | v1 has no delete code path at all; Phase 5 uses Trash only |
| Credential leak | `credentials.json`/`token.json` gitignored, never shared |

## 5. Decisions from initial review (2026-12-18)

1. Taxonomy in §1 approved as-is; tune `rules.yaml` after seeing real audit data.
2. Existing folders assumed intentional — audit adds merge-candidate
   reporting instead of exclusions. Add perfect folders to
   `exclude_folder_names` in `config.yaml` if any should be left alone.
3. Topic-based organizing planned as v2, on top of the type rules.
4. My Drive only for v1; Shared Drives deferred.

## 6. Next step

Phase 1 live audit done (2026-12-18): 24,276 files / 39.4 GB. Main findings:
15k+ files are venv/site-packages/__pycache__ trees; 5,660 exact-duplicate
groups (1.6 GB); duplicate projects (Ringo Translator ×2, DudeTzy ×3).
Phase 2 chosen target: venv purge plan (`src/plan.py`, offline from cache) →
`reports/venv_purge_plan_2026-12-18.csv`: 288 Tier-A subtrees proposed for
Trash (12,687 files, 308 MB), 2 Tier-B site-packages subtrees review-only.
You review/veto rows → Phase 3 apply (Trash only, re-verify + undo log).
No Drive writes until you sign off on the CSV.
