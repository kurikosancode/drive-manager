# Drive Manager — Plan (GUI + multi-account + Ringo integration)

Status: **All phases built 2026-12-20 (Linux Mint): Phase 0 multi-account core, Phase 1 Tkinter GUI + desktop shortcut, Phase 2 routing/transfers, Phase 3 Ringo bridge, Phase 4 polish (monthly audit reminder + Audit ALL, new-folder delta plans, shared-folder shortcut mirrors, manual routing moves, Linux packaging script).** Decisions locked 2026-12-19 (§6).
Locked: Desktop Tkinter GUI · main account first (multi-account plumbing ready) ·
distribution = rule-based routing for new uploads (primary) ·
Ringo: PC pipeline → Drive Manager uploads (replaces drive_sync role).
Written 2026-12-19, based on the current drive_organizer (single-account
CLI: audit → dry-run plans → verified apply with undo logs) and the
existing ringo_organizer project (phone screenshot sorting + Drive upload).

## 1. Vision

One local app ("Drive Manager") that:

1. Manages **multiple Google accounts/drives** side by side (personal,
   school/alt accounts such as `frickkun`, `kurtjustine.arnoco`…),
   each with its own quota meter and its own token.
2. Has a **GUI** — no need to ask an AI agent to run sorting. Pick an
   account, click Audit → review plan → Approve → Execute, with progress.
3. Can **distribute files between drives**: move/copy files from account
   A to account B (quota balancing, separation personal vs school,
   backups), with dry-run plans and verification like today's apply.
4. **Connects to Ringo Organizer**: phone screenshots are sorted by the
   Ringo pipeline (CLIP/OCR categories), then uploaded/routed by the
   Drive Manager into the right account + topic folder
   (e.g. Anime → `Media_Assets/` on the account with space).

## 2. Current state (what exists)

| Piece | Where | Notes |
|---|---|---|
| Single-account OAuth | `drive_organizer/src/auth.py`, `credentials.json`/`token.json` | Read-only for audit, full `drive` for apply; scope-bug fixes landed |
| Organize engine | `src/inventory.py`, `classify.py`, `plan.py`, `duplicate_projects.py`, `topics.py`, `type_sort.py`, `exact_dupes.py`, `empty_sweep.py`, `review_cleanup.py`, `root_tidy.py` | All offline-from-cache dry-run plans + verified apply + undo logs; 53 tests |
| Rules | `rules.yaml` (types), `topics.yaml` (topics) | Editable without code changes |
| Ringo classification | `ringo_organizer/organize.py`, `classifier.py`, `config.yaml` | CLIP+OCR categories (Duolingo/Anime/Games/Memes/…), `_Review/` gate, `report.csv` |
| Ringo Drive upload | `ringo_organizer/drive_sync.py` | Uploads `sorted_v*/<Category>/` to `Ringo/<Category>/`; own credentials, scope = `drive.file` only (can only see/manage files it uploaded itself) |
| Ringo GUIs | `ringo_organizer/gui.py` (+ app/settings/labeler GUIs) | Tkinter; runs organizer as subprocess, streams PROGRESS lines, cancellable |
| Phone side | `ringo_organizer/android/` + APK | Android app exists; exact upload path TBD (§6) |

## 3. Target architecture

```
┌──────────────────────── Drive Manager (local app) ────────────────────────┐
│  GUI (account picker, quota cards, plan tables, approve/execute, progress) │
├───────────────────────────────────────────────────────────────────────────┤
│  Account registry (accounts.yaml)                                         │
│    main:     credentials_main.json     token_main.json     (full drive)   │
│    frickkun: credentials_frickkun.json token_frickkun.json (full drive)   │
│    ringo:    (existing ringo token, drive.file — re-auth to full scope)   │
├───────────────────────────────────────────────────────────────────────────┤
│  Core engine (refactored from current CLI, account-aware)                 │
│    auth.get_service(account, scopes)   inventory(account)  -> cache per acct│
│    classify / topics / dupes / venv (rules.yaml, topics.yaml)             │
│    plans (dry-run CSV per account)     apply (verify -> execute -> undo)  │
│    transfers (NEW: cross-drive copy/move/shortcut, md5-verify, quota-     │
│               aware routing rules: category/topic -> target account)      │
├───────────────────────────────────────────────────────────────────────────┤
│  Ringo bridge                                                             │
│    ingest folder per account  <-  drive_sync / phone upload               │
│    category map: Duolingo/Anime/Games/Memes -> topic/account routing       │
│    (optionally launches ringo organize.py as subprocess, like its GUI)    │
└───────────────────────────────────────────────────────────────────────────┘
        │ OAuth per account              │ Drive API per account
        ▼                                ▼
   Google accounts: main / frickkun / kurtjustine.arnoco / …
```

Key design points:

- **One OAuth client can authorize many accounts** if each account is a
  test user on the same consent screen (or the app is published).
  Tokens are per-account files; the registry maps name → credential/token
  paths + scopes. Existing files migrate: current `credentials.json`/
  `token.json` become the `main` account; Ringo's pair becomes the
  `ringo` account (needs one re-auth to widen `drive.file` → `drive`).
- **Caches/plans/logs get an account dimension**: `reports/<account>/`,
  `logs/<account>/`, enriched rows gain `account_id`. Cross-drive plans
  reference `(account, file_id)` pairs.
- **Cross-drive "move" is copy-verify-delete, never atomic**: download
  (or export for Google-native) → upload to target → verify size+md5 →
  only then trash source. Shortcuts are the cheap alternative when a
  mirror is enough (no quota cost on target beyond the shortcut).
- **Routing rules** (`routing.yaml`): topic/category → target account,
  e.g. `Videos -> account with most free quota`, `School docs -> school
  account`. GUI shows projected quota after distribution before executing.
- **GUI reuses the proven pattern** from `ringo_organizer/gui.py`:
  engine runs as a cancellable subprocess, logs/PROGRESS streamed into
  the window, dry-run is the default, Execute needs explicit confirm.

## 4. Phases

### Phase 0 — Multi-account core (no GUI yet)
- `accounts.yaml` registry + `auth.get_service(account, scopes)` +
  `about`/quota per account; migrate current pair to `main`.
- `inventory` gains `--account` (default main); caches under
  `reports/<account>/`; `account_id` stamped on enriched rows.
- CLI parity check: existing single-account workflow unchanged for `main`.
- Tests for registry loading, per-account token paths, scope coverage
  (building on the `needs_new_flow` fixes).

### Phase 1 — GUI MVP (desktop)
- Tkinter app (`drive_manager_gui.py`, mirroring ringo's `gui.py`):
  Accounts tab (add account via browser OAuth, quota cards from
  `about`), Audit button (subprocess inventory, progress), Plan tab
  (choose plan type per account, table preview of the CSV), Execute
  button (confirm dialog → subprocess apply, streamed log, undo button
  per log).
- Double-click `.bat` launcher like Ringo's.

### Phase 2 — Rule-based routing (primary distribution mode, per §6)
- `routing.yaml`: rules mapping (source: ingest folder / Ringo category /
  topic / type) → (target account, target folder). New uploads and
  existing folders can be routed by rule; GUI shows projected quota
  per account before executing.
- Transfer engine underneath: plan CSV rows `(src_account, file,
  dst_account, dst_folder, action=copy|move|shortcut)`; executor does
  download→upload (resumable) → md5/size verify → trash source
  (move only) → undo log. Google-native files cross-drive need
  export/import — plan flags these explicitly; shortcuts where enough.
- Manual one-off cross-drive moves/balancing can reuse the same engine
  later (Phase 4), but routing of new uploads is the v1 distribution path.

### Phase 3 — Ringo Organizer bridge (PC pipeline → Manager uploads)
- Ringo pipeline stays on PC (`organize.py` classification unchanged);
  the Drive Manager's upload/routing step replaces `drive_sync.py`:
  `sorted_v*/<Category>/` local folders are routed via `routing.yaml`
  to (account, folder) — e.g. Anime/Games → Media_Assets on target acct,
  Duolingo → its own folder, _Review → review landing folder.
- GUI can launch the Ringo organize subprocess (same pattern as
  `ringo_organizer/gui.py`) then offer the upload step in one flow.
- Duplicate screenshot handling stays in Ringo (hash dedupe there);
  Manager can dedupe again post-upload by md5 across accounts if wanted.
- Android app path unchanged for now (USB copy to PC, per Ringo PLAN).

### Phase 4 — Polish (optional)
- Monthly audit reminder/one-click, new-top-folder delta plans,
  shared-folder shortcut mirrors into topics, packaged .exe via PyInstaller.

## 5. Risks / constraints

| Risk | Mitigation |
|---|---|
| OAuth test-user tokens expire ~7 days | Publish the consent app (own accounts only) or re-approve per account; GUI shows per-account token expiry |
| Ringo token is `drive.file` scope only | One-time re-auth to full `drive` scope during migration |
| Cross-drive move = copy+delete, not atomic | Copy → verify md5/size → trash source; undo log; never delete first |
| Quota double-count during transfers | Dry-run projects quota; executor checks target free space per file |
| API rate limits | Per-account quotas actually help distribute load; existing backoff reused |
| GUI blocking on long ops | Subprocess + streamed PROGRESS, cancel button (Ringo GUI pattern) |

## 6. Decisions locked 2026-12-19

1. **GUI form: Desktop Tkinter** — matches `ringo_organizer/gui.py`
   subprocess pattern, double-click launcher, no new dependencies.
2. **Accounts: main only first** — migrate current credentials as
   `main`; registry/plumbing supports adding accounts later without
   redesign (each new account = its own credentials/token pair +
   test-user approval on the consent screen, or its own OAuth client).
3. **Distribution primary: rule-based routing for new uploads** —
   `routing.yaml` maps source (Ringo category / topic / type / ingest
   folder) → target account+folder. Manual cross-drive move/copy and
   shortcut mirrors reuse the same transfer engine in Phase 4.
4. **Ringo flow: PC pipeline → Manager uploads** — Ringo classification
   unchanged on PC; Manager replaces `drive_sync.py` as the upload/
   routing step. Android/USB import path unchanged.
5. **Runs on this PC only** (implicit in Tkinter choice); phone access
   would be a later mode, not v1.

## 7. Build order after approval

Phase 0 (multi-account core, main migrated, CLI parity) →
Phase 1 (Tkinter GUI MVP for main: audit/plan/execute/undo) →
Phase 2 (routing.yaml + transfer engine) →
Phase 3 (Ringo bridge replacing drive_sync) →
Phase 4 (add alt accounts, manual distribution, shortcuts, polish).
