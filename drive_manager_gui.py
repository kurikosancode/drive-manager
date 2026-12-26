"""Drive Manager GUI (Phase 1) - Tkinter front end for the CLI engine.

Accounts tab: pick an account, see its quota, run the read-only audit.
Plan tab: generate a dry-run plan, preview its CSV, execute with an
explicit confirm. Undo tab: restore any apply run from its log.

Long operations run as cancellable subprocesses with streamed output,
mirroring ringo_organizer/gui.py. Nothing here touches Drive directly.

Run:  python3 drive_manager_gui.py     (Mint/Debian: sudo apt install python3-tk)
"""
import csv
import glob
import os
import queue
import subprocess
import sys
import threading
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # Linux Mint/Debian ships Tkinter as a system package
    tk = None

from src.accounts import (
    UnknownAccountError,
    delete_account,
    get_account,
    load_registry,
    register_account,
    rename_account,
    resolve_paths,
    update_account,
)
from src.ringo_bridge import (
    build_organize_command,
    default_ringo_dir,
    detect_sorted_dir,
    scan_sorted,
    summarize_scan,
)
from src.routing import load_routing_config, save_routing_config

try:
    from theme import CONSOLE_BG, CONSOLE_FG, FONT_MONO, apply_theme, human_bytes, make_scrollable
except Exception:  # Tkinter unavailable: GUI entry point handles it
    apply_theme = None
    CONSOLE_BG, CONSOLE_FG, FONT_MONO = "#111418", "#d8dee9", ("monospace", 9)

    def human_bytes(n):
        return f"{int(n or 0):,} B"

# Label -> (module, plan CSV prefix). One-off historical planners
# (review_cleanup, root_tidy) are intentionally not offered here.
PLAN_TYPES = {
    "Venv / junk purge": ("src.plan", "venv_purge_plan_"),
    "Duplicate projects": ("src.duplicate_projects", "duplicate_projects_plan_"),
    "Exact duplicates": ("src.exact_dupes", "exact_duplicates_plan_"),
    "Loose root files by type": ("src.type_sort", "loose_root_plan_"),
    "Topic organizing": ("src.topics", "topic_plan_"),
    "New top-level folders (delta)": ("src.delta", "new_folders_plan_"),
    "Shared-folder shortcuts": ("src.shortcuts", "shortcuts_plan_"),
    "Empty-folder sweep": ("src.empty_sweep", "empty_sweep_plan_"),
}


def _sorted(glob_pattern):
    return sorted(glob.glob(os.path.join(ROOT, glob_pattern)))


def account_reports_dir(account):
    return os.path.join(ROOT, "reports", account)


def account_logs_dir(account):
    return os.path.join(ROOT, "logs", account)


def find_latest_inventory(account):
    hits = _sorted(os.path.join("reports", account, "inventory_*.json"))
    if not hits and account == "main":
        hits = _sorted(os.path.join("reports", "inventory_*.json"))
    return hits[-1] if hits else None


def list_plan_csvs(account):
    hits = _sorted(os.path.join("reports", account, "*_plan_*.csv"))
    if account == "main":
        hits += [p for p in _sorted(os.path.join("reports", "*_plan_*.csv"))
                 if p not in hits]
    # Routing plans are cross-account and live in reports/ root.
    hits += [p for p in _sorted(os.path.join("reports", "transfer_plan_*.csv"))
             if p not in hits]
    hits += [p for p in _sorted(os.path.join("reports", "ringo_upload_plan_*.csv"))
             if p not in hits]
    hits += [p for p in _sorted(os.path.join("reports", "local_upload_plan_*.csv"))
             if p not in hits]
    return hits


def list_apply_logs(account):
    hits = _sorted(os.path.join("logs", account, "apply_*.jsonl"))
    if account == "main":
        hits += [p for p in _sorted(os.path.join("logs", "apply_*.jsonl"))
                 if p not in hits]
    hits += [p for p in _sorted(os.path.join("logs", "transfer_*.jsonl"))
             if p not in hits]
    hits += [p for p in _sorted(os.path.join("logs", "ringo_*.jsonl"))
             if p not in hits]
    return hits


def find_latest_transfer_plan():
    hits = _sorted(os.path.join("reports", "transfer_plan_*.csv"))
    return hits[-1] if hits else None


def find_latest_bridge_plan():
    hits = _sorted(os.path.join("reports", "ringo_upload_plan_*.csv"))
    return hits[-1] if hits else None


def find_latest_local_plan():
    hits = _sorted(os.path.join("reports", "local_upload_plan_*.csv"))
    return hits[-1] if hits else None


RINGO_COMPRESS_PRESETS = {
    "Smallest (recommended)": (28, 720),
    "Balanced": (23, 1080),
    "High quality": (18, 0),
}

DRIVE_SORT_PATTERNS = {
    "Category + date + name": "category-date",
    "Date + name": "date",
    "Original name": "original",
    "Sequential": "sequential",
}


class DriveManagerApp:
    def __init__(self, root):
        self.root = root
        root.title("Drive Manager")
        root.geometry("1020x720")
        root.minsize(760, 520)
        self._dark = False
        if apply_theme is not None:
            apply_theme(root, dark=False)
        try:
            from PIL import Image as _PILImage, ImageTk as _ImageTk
            _logo = _PILImage.open(os.path.join(ROOT, "assets", "icon.png"))
            _logo.thumbnail((48, 48))
            self._icon_photo = _ImageTk.PhotoImage(_logo)
            root.iconphoto(True, self._icon_photo)
        except Exception:
            pass  # icon is decorative
        self.proc = None
        self._running_kind = None
        self._pending_commands = []   # queued commands for "all plans" runs
        self._sequence_label = ""
        self._sequence_total = 0
        self._sequence_done = 0
        self.messages = queue.Queue()
        self.plan_files = []
        self.log_files = []

        self.account_var = tk.StringVar()
        self.email_var = tk.StringVar(value="(quota not loaded)")
        self.usage_var = tk.StringVar(value="")
        self.plan_type_var = tk.StringVar(value=next(iter(PLAN_TYPES)))
        self.plan_csv_var = tk.StringVar()
        self.log_csv_var = tk.StringVar()
        _ringo = default_ringo_dir()
        self.ringo_dir_var = tk.StringVar(value=_ringo)
        self.ringo_input_var = tk.StringVar()
        self.ringo_sorted_var = tk.StringVar(value=os.path.join(_ringo, "sorted"))
        self.ringo_backend_var = tk.StringVar(value="clip")
        self.ringo_ocr_var = tk.BooleanVar(value=True)
        self.ringo_dedupe_var = tk.BooleanVar(value=False)
        self.ringo_compress_var = tk.StringVar(value="Smallest (recommended)")
        self.ringo_encoder_var = tk.StringVar(value="Auto")
        self.ringo_account_var = tk.StringVar(value="(routing rules)")
        self.ringo_status_var = tk.StringVar(value="")
        self.route_folder_var = tk.StringVar()
        self.route_account_var = tk.StringVar(value="main")
        self.route_target_var = tk.StringVar()
        self.route_action_var = tk.StringVar(value="copy")
        self.route_overrides = []
        self.local_inputs = []
        self.local_dedupe_var = tk.BooleanVar(value=False)
        self.drive_root_var = tk.StringVar(value="")
        self.drive_pattern_var = tk.StringVar(value="Category + date + name")
        self.drive_by_year_var = tk.BooleanVar(value=False)
        self.drive_by_month_var = tk.BooleanVar(value=False)
        self.local_by_year_var = tk.BooleanVar(value=False)
        self.local_by_month_var = tk.BooleanVar(value=False)
        self.drive_include_shared_var = tk.BooleanVar(value=False)
        self.drive_upload_report_var = tk.BooleanVar(value=True)
        self.drive_manual_dest_var = tk.StringVar(value="")
        self.local_target_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="Ready")
        self.last_audit_var = tk.StringVar(value="")
        self.audit_reminder_days = 30
        try:
            import yaml as _yaml

            with open(os.path.join(ROOT, "config.yaml"), encoding="utf-8") as _f:
                self.audit_reminder_days = int(
                    (_yaml.safe_load(_f) or {}).get("audit_reminder_days") or 30)
        except Exception:
            pass

        self._build_header()
        self._build_notebook()
        self._build_log_pane()
        self.refresh_ringo_status()
        self.refresh_routing_table()
        self.refresh_accounts()
        self.refresh_drive_tree()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(120, self._poll_messages)

    # ---- layout -----------------------------------------------------
    def _build_header(self):
        top = ttk.Frame(self.root, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="Account:").pack(side="left")
        self.account_combo = ttk.Combobox(
            top, textvariable=self.account_var, state="readonly", width=24)
        self.account_combo.pack(side="left", padx=(4, 12))
        self.account_combo.bind("<<ComboboxSelected>>", lambda e: self._on_account_changed())
        self.theme_btn = ttk.Button(top, text="☾ Dark",
                                    command=self._toggle_theme)
        self.theme_btn.pack(side="right", padx=6)
        # Action buttons on their own row so nothing clips at min width.
        actions = ttk.Frame(self.root, padding=(8, 0, 8, 4))
        actions.pack(fill="x")
        ttk.Button(actions, text="Add account...", command=self.add_account).pack(side="left")
        ttk.Button(actions, text="Account settings...", command=self.account_settings).pack(side="left", padx=6)
        ttk.Button(actions, text="Refresh quota", command=self.refresh_quota).pack(side="left", padx=6)
        ttk.Button(actions, text="Run audit (read-only)", command=self.run_audit).pack(side="left")
        ttk.Button(actions, text="Audit ALL accounts", command=self.audit_all_accounts).pack(side="left", padx=6)
        self.cancel_btn = ttk.Button(actions, text="Cancel", command=self.cancel_run, state="disabled")
        self.cancel_btn.pack(side="left", padx=6)

        quota = ttk.LabelFrame(self.root, text="Google storage quota", padding=6)
        quota.pack(fill="x", padx=8)
        ttk.Label(quota, textvariable=self.email_var).pack(anchor="w")
        ttk.Label(quota, textvariable=self.usage_var).pack(anchor="w")
        ttk.Label(quota, textvariable=self.last_audit_var).pack(anchor="w")

    def _toggle_theme(self):
        self._dark = not self._dark
        if apply_theme is not None:
            apply_theme(self.root, dark=self._dark)
        if hasattr(self, "theme_btn"):
            self.theme_btn.configure(
                text="☀ Light" if self._dark else "☾ Dark")

    def _select_tab(self, key):
        self._current_tab = key
        self._tab_frames[key].tkraise()
        self._sync_segments()

    def _sync_segments(self):
        if not hasattr(self, "_seg_btns"):
            return
        for key, btn in self._seg_btns.items():
            btn.configure(style="SegmentSelected.TButton"
                          if key == getattr(self, "_current_tab", None)
                          else "Segment.TButton")

    def _build_notebook(self):
        seg = ttk.Frame(self.root, padding=(8, 6, 8, 0))
        seg.pack(fill="x")
        self._seg_btns = {}
        content = ttk.Frame(self.root)
        content.pack(fill="both", expand=True, padx=8, pady=6)
        content.grid_rowconfigure(0, weight=1)
        content.columnconfigure(0, weight=1)

        plan_tab = ttk.Frame(content, padding=8)
        plan_tab.grid(row=0, column=0, sticky="nsew")
        row = ttk.Frame(plan_tab)
        row.pack(fill="x")
        ttk.Label(row, text="Plan type:").pack(side="left")
        ttk.Combobox(row, textvariable=self.plan_type_var, state="readonly",
                     values=list(PLAN_TYPES), width=26).pack(side="left", padx=4)
        ttk.Button(row, text="Generate dry-run plan", command=self.generate_plan).pack(side="left")
        ttk.Button(row, text="Generate ALL plans", command=self.generate_all_plans).pack(side="left", padx=6)

        row2 = ttk.Frame(plan_tab)
        row2.pack(fill="x", pady=(8, 4))
        ttk.Label(row2, text="Plan CSV:").pack(side="left")
        self.plan_combo = ttk.Combobox(
            row2, textvariable=self.plan_csv_var, state="readonly", width=48)
        self.plan_combo.pack(side="left", padx=4, fill="x", expand=True)
        self.plan_combo.bind("<<ComboboxSelected>>", lambda e: self.load_preview())
        ttk.Button(row2, text="Refresh", command=lambda: self.refresh_plan_csvs()).pack(side="left")

        tree_frame = ttk.Frame(plan_tab)
        tree_frame.pack(fill="both", expand=True, pady=4)
        self.tree = ttk.Treeview(tree_frame, show="headings")
        yscroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        xscroll = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        row3 = ttk.Frame(plan_tab)
        row3.pack(fill="x", pady=(4, 0))
        ttk.Button(row3, text="Execute selected plan...",
                   command=self.execute_plan).pack(side="left")
        ttk.Button(row3, text="Execute ALL plans...",
                   command=self.execute_all_plans).pack(side="left", padx=6)
        ttk.Label(
            row3,
            text="Execute re-verifies every row live, moves/deletes only verified "
                 "rows (Trash = recoverable ~30 days), and writes an undo log.",
        ).pack(side="left", padx=8)

        row4 = ttk.Frame(plan_tab)
        row4.pack(fill="x", pady=(8, 0))
        ttk.Label(row4, text="Cross-account routing:").pack(side="left")
        ttk.Button(row4, text="Generate routing plan",
                   command=self.generate_routing_plan).pack(side="left", padx=6)
        ttk.Button(row4, text="Execute routing plan...",
                   command=lambda: self.execute_routing_plan()).pack(side="left")

        ringo_tab = ttk.Frame(content, padding=8)
        ringo_tab.grid(row=0, column=0, sticky="nsew")
        for row_idx, (label, var, browse_cmd) in enumerate([
            ("Ringo project folder:", self.ringo_dir_var, self._browse_ringo_dir),
            ("Screenshots input folder:", self.ringo_input_var, self._browse_ringo_input),
            ("Sorted output folder:", self.ringo_sorted_var, self._browse_ringo_sorted),
        ]):
            ttk.Label(ringo_tab, text=label).grid(row=row_idx, column=0, sticky="w", pady=4)
            ttk.Entry(ringo_tab, textvariable=var, width=72).grid(row=row_idx, column=1, sticky="ew", padx=4)
            ttk.Button(ringo_tab, text="Browse...", command=browse_cmd).grid(row=row_idx, column=2)
        ringo_tab.columnconfigure(1, weight=1)

        opt = ttk.Frame(ringo_tab)
        opt.grid(row=3, column=0, columnspan=3, sticky="w", pady=6)
        ttk.Label(opt, text="Backend:").pack(side="left")
        ttk.Combobox(opt, textvariable=self.ringo_backend_var, state="readonly",
                     values=["clip", "mock"], width=10).pack(side="left", padx=4)
        ttk.Checkbutton(opt, text="OCR keywords", variable=self.ringo_ocr_var).pack(side="left", padx=6)

        opt2 = ttk.Frame(ringo_tab)
        opt2.grid(row=4, column=0, columnspan=3, sticky="w", pady=2)
        ttk.Label(opt2, text="Video compression:").pack(side="left", padx=(10, 2))
        ttk.Combobox(opt2, textvariable=self.ringo_compress_var,
                     state="readonly", width=20,
                     values=["Smallest (recommended)", "Balanced",
                             "High quality"]).pack(side="left", padx=4)
        ttk.Label(opt2, text="Encoder:").pack(side="left", padx=(6, 2))
        ttk.Combobox(opt2, textvariable=self.ringo_encoder_var,
                     state="readonly", width=9,
                     values=["Auto", "GPU", "CPU"]).pack(side="left", padx=4)

        opt3 = ttk.Frame(ringo_tab)
        opt3.grid(row=5, column=0, columnspan=3, sticky="w", pady=2)
        ttk.Checkbutton(opt3, text="Skip files whose md5 already exists on Drive",
                        variable=self.ringo_dedupe_var).pack(side="left", padx=6)
        ttk.Label(opt3, text="Upload account:").pack(side="left", padx=(10, 2))
        self.ringo_account_combo = ttk.Combobox(
            opt3, textvariable=self.ringo_account_var, state="readonly", width=17)
        self.ringo_account_combo.pack(side="left")

        btns = ttk.Frame(ringo_tab)
        btns.grid(row=6, column=0, columnspan=3, sticky="w", pady=4)
        ttk.Button(btns, text="Run Ringo organizer", command=self.run_ringo_organize).pack(side="left")
        ttk.Button(btns, text="Organize + plan",
                   command=self.organize_and_plan).pack(side="left", padx=6)
        ttk.Button(btns, text="Generate upload plan",
                   command=self.generate_bridge_plan).pack(side="left")
        ttk.Button(btns, text="Upload planned…",
                   command=lambda: self.execute_bridge_plan()).pack(side="left", padx=6)

        flow_label = ttk.Label(
            ringo_tab, wraplength=700, justify="left",
            text="Flow: pick the screenshots folder, Run Ringo organizer (CLIP/OCR "
                 "sorting, originals untouched), Generate upload plan (routing.yaml "
                 "sends each category to an account/folder), Upload planned files "
                 "(confirm; already-uploaded files are skipped).")
        flow_label.grid(row=7, column=0, columnspan=3, sticky="w", pady=6)
        ttk.Label(ringo_tab, textvariable=self.ringo_status_var, wraplength=700,
                  justify="left").grid(row=8, column=0, columnspan=3, sticky="w")

        routing_page = ttk.Frame(content, padding=8)
        routing_page.grid(row=0, column=0, sticky="nsew")
        # Scrollable: the overrides form + Local PC upload card together
        # exceed small window heights and used to clip off the bottom.
        routing_tab = make_scrollable(routing_page, padding=0)
        ttk.Label(
            routing_tab, wraplength=920, justify="left",
            text="Per-folder overrides win over routing.yaml rules for Drive folders, "
                 "PC input folders, and Ringo categories. Saving rewrites routing.yaml "
                 "(YAML comments are not preserved).").pack(anchor="w", pady=(0, 6))
        self.route_tree = ttk.Treeview(
            routing_tab, columns=("folder", "account", "target", "action"),
            show="headings", height=7)
        for col, text, width in [("folder", "Source folder", 240),
                                 ("account", "Target account", 160),
                                 ("target", "Target folder", 260),
                                 ("action", "Action", 100)]:
            self.route_tree.heading(col, text=text)
            self.route_tree.column(col, width=width, anchor="w")
        self.route_tree.pack(fill="x", pady=(0, 6))
        self.route_tree.bind("<<TreeviewSelect>>", lambda e: self._fill_override_form())

        form = ttk.Frame(routing_tab)
        form.pack(fill="x", pady=2)
        ttk.Label(form, text="Source folder:").pack(side="left")
        ttk.Entry(form, textvariable=self.route_folder_var, width=22).pack(side="left", padx=4)
        ttk.Label(form, text="Account:").pack(side="left")
        self.route_account_combo = ttk.Combobox(
            form, textvariable=self.route_account_var, state="readonly", width=16)
        self.route_account_combo.pack(side="left", padx=4)
        ttk.Label(form, text="Target folder:").pack(side="left")
        ttk.Entry(form, textvariable=self.route_target_var, width=22).pack(side="left", padx=4)
        ttk.Label(form, text="Action:").pack(side="left")
        ttk.Combobox(form, textvariable=self.route_action_var, state="readonly",
                     values=["copy", "move", "shortcut"], width=10).pack(side="left", padx=4)
        btns = ttk.Frame(routing_tab)
        btns.pack(fill="x", pady=4)
        ttk.Button(btns, text="Add / update override", command=self.save_override).pack(side="left")
        ttk.Button(btns, text="Delete selected", command=self.delete_override).pack(side="left", padx=6)

        local_frame = ttk.LabelFrame(routing_tab, text="Local PC -> cloud upload", padding=8)
        local_frame.pack(fill="both", expand=True, pady=(10, 0))
        self.local_list = tk.Listbox(local_frame, height=5)
        self.local_list.pack(fill="x", pady=(0, 6))
        local_btns = ttk.Frame(local_frame)
        local_btns.pack(fill="x", pady=2)
        ttk.Button(local_btns, text="Add folder...", command=self.add_local_folder).pack(side="left")
        ttk.Button(local_btns, text="Add files...", command=self.add_local_files).pack(side="left", padx=6)
        ttk.Button(local_btns, text="Remove selected", command=self.remove_local_selected).pack(side="left")
        ttk.Button(local_btns, text="Clear", command=self.clear_local_inputs).pack(side="left", padx=6)
        ttk.Checkbutton(local_btns, text="Skip files whose md5 exists on Drive",
                        variable=self.local_dedupe_var).pack(side="left", padx=6)
        ttk.Checkbutton(local_btns, text="By year",
                        variable=self.local_by_year_var).pack(side="left", padx=6)
        ttk.Checkbutton(local_btns, text="By month",
                        variable=self.local_by_month_var).pack(side="left", padx=4)
        local_btns2 = ttk.Frame(local_frame)
        local_btns2.pack(fill="x", pady=4)
        ttk.Button(local_btns2, text="Generate local upload plan",
                   command=self.generate_local_plan).pack(side="left")
        ttk.Button(local_btns2, text="Execute local upload plan...",
                   command=lambda: self.execute_local_plan()).pack(side="left", padx=6)
        dest_row = ttk.Frame(local_frame)
        dest_row.pack(fill="x", pady=2)
        ttk.Label(dest_row, text="Drive destination (blank = routing rules):").pack(
            side="left", padx=4)
        ttk.Entry(dest_row, textvariable=self.local_target_var,
                  width=36).pack(side="left", padx=4)
        ttk.Label(dest_row, text="e.g. Archive/2026/Phone — shared folders need Editor access",
                  style="Muted.TLabel").pack(side="left", padx=6)
        ttk.Label(local_frame, wraplength=900, justify="left",
                  text="Copy + preserve tree: local originals stay put; unmatched "
                       "source folders become review rows until you assign them above."
                  ).pack(anchor="w")

        undo_tab = ttk.Frame(content, padding=8)
        undo_tab.grid(row=0, column=0, sticky="nsew")
        row = ttk.Frame(undo_tab)
        row.pack(fill="x")
        ttk.Label(row, text="Apply log:").pack(side="left")
        self.log_combo = ttk.Combobox(
            row, textvariable=self.log_csv_var, state="readonly", width=72)
        self.log_combo.pack(side="left", padx=4, fill="x", expand=True)
        ttk.Button(row, text="Refresh", command=lambda: self.refresh_logs()).pack(side="left")
        ttk.Button(undo_tab, text="Undo selected run...",
                   command=self.undo_selected).pack(anchor="w", pady=8)
        ttk.Label(
            undo_tab,
            text="Restores trashed items (within ~30 days) and moves moved files back.",
        ).pack(anchor="w")

        # --- Drive tab: mini directory + rename/sort existing files ---
        drive_tab = ttk.Frame(content, padding=8)
        drive_tab.grid(row=0, column=0, sticky="nsew")
        drow = ttk.Frame(drive_tab)
        drow.pack(fill="x", pady=(0, 4))
        ttk.Label(drow, text="Folder:").pack(side="left", padx=4)
        ttk.Entry(drow, textvariable=self.drive_root_var, width=34).pack(
            side="left", padx=4)
        ttk.Label(drow, text="Pattern:").pack(side="left", padx=(10, 4))
        ttk.Combobox(drow, textvariable=self.drive_pattern_var, width=24,
                     state="readonly",
                     values=list(DRIVE_SORT_PATTERNS)).pack(side="left", padx=4)
        ttk.Checkbutton(drow, text="By year",
                        variable=self.drive_by_year_var).pack(side="left", padx=4)
        ttk.Checkbutton(drow, text="By month",
                        variable=self.drive_by_month_var).pack(side="left", padx=4)
        ttk.Checkbutton(drow, text="Include shared (Editor only)",
                        variable=self.drive_include_shared_var).pack(
                            side="left", padx=4)
        ttk.Button(drow, text="↻ Re-audit & Refresh",
                   command=self._reaudit_drive_tree).pack(side="left", padx=6)
        ttk.Button(drow, text="Refresh Directory",
                   command=self.refresh_drive_tree).pack(side="left", padx=6)
        srow = ttk.Frame(drive_tab)
        srow.pack(fill="x", pady=(0, 4))
        ttk.Button(srow, text="Generate Sort Plan",
                   command=self.generate_drive_sort_plan).pack(side="left", padx=4)
        ttk.Button(srow, text="Execute Sort Plan...",
                   command=self.execute_drive_sort_plan).pack(side="left", padx=4)
        ttk.Label(srow,
                  text="Sort = metadata-only rename/move from the latest audit "
                       "inventory (no downloads). Plans are dry-run CSVs; "
                       "execute writes an undo log.",
                  wraplength=740, justify="left",
                  style="Muted.TLabel").pack(side="left", padx=8)
        arow = ttk.Frame(drive_tab)
        arow.pack(fill="x", pady=2)
        ttk.Label(arow, text="Shared folder:").pack(side="left", padx=4)
        ttk.Button(arow, text="Analyze + Generate Simplify Plan",
                   command=self._analyze_shared_folder).pack(side="left", padx=4)
        ttk.Button(arow, text="Execute Simplify Plan…",
                   command=self._execute_simplify_plan).pack(side="left", padx=4)
        ttk.Checkbutton(arow, text="Upload report to Drive folder",
                        variable=self.drive_upload_report_var).pack(
                            side="left", padx=6)
        ttk.Button(arow, text="🎬 Compress Videos…",
                   command=self._compress_drive_videos).pack(side="left", padx=6)
        mrow = ttk.Frame(drive_tab)
        mrow.pack(fill="x", pady=2)
        ttk.Label(mrow, text="Manual destination for root folder:").pack(
            side="left", padx=4)
        ttk.Entry(mrow, textvariable=self.drive_manual_dest_var,
                  width=40).pack(side="left", padx=4)
        ttk.Label(mrow, text="unclear folders only — applied to next plan",
                  style="Muted.TLabel").pack(side="left", padx=6)
        urow = ttk.Frame(drive_tab)
        urow.pack(fill="x", pady=2)
        ttk.Label(urow, text="Unsorted:").pack(side="left", padx=4)
        ttk.Button(urow, text="Plan Unsorted Placement",
                   command=self._plan_unsorted).pack(side="left", padx=4)
        ttk.Button(urow, text="Execute Unsorted Plan…",
                   command=self._execute_unsorted_plan).pack(side="left", padx=4)
        tree_frame = ttk.Frame(drive_tab)
        tree_frame.pack(fill="both", expand=True, pady=4)
        self.drive_tree = ttk.Treeview(
            tree_frame, columns=("files", "size"), show="tree headings")
        self.drive_tree.heading("#0", text="Folder")
        self.drive_tree.heading("files", text="Files")
        self.drive_tree.heading("size", text="Size")
        self.drive_tree.column("#0", width=460)
        self.drive_tree.column("files", width=120, anchor="e")
        self.drive_tree.column("size", width=160, anchor="e")
        dtree_scroll = ttk.Scrollbar(tree_frame, orient="vertical",
                                     command=self.drive_tree.yview)
        self.drive_tree.configure(yscrollcommand=dtree_scroll.set)
        self.drive_tree.pack(side="left", fill="both", expand=True)
        dtree_scroll.pack(side="right", fill="y")
        self.drive_tree.bind("<Double-1>", self._drive_tree_open)

        self._tab_frames = {
            "plan": plan_tab, "ringo": ringo_tab, "routing": routing_page,
            "undo": undo_tab, "drive": drive_tab,
        }
        for key, label in (("plan", "Plan & Execute"), ("ringo", "Ringo"),
                           ("routing", "Routing"), ("undo", "Undo"),
                           ("drive", "Drive")):
            btn = ttk.Button(seg, text=label, style="Segment.TButton",
                             command=lambda k=key: self._select_tab(k))
            btn.pack(side="left", padx=2)
            self._seg_btns[key] = btn
        self._select_tab("plan")

    # ---- Drive tab: mini directory + rename/sort ---------------------
    def _latest_inventory_csv(self, account):
        hits = sorted(glob.glob(os.path.join(
            account_reports_dir(account), "inventory_*.csv")))
        return hits[-1] if hits else None

    def refresh_drive_tree(self):
        if not hasattr(self, "drive_tree"):
            return
        for item in self.drive_tree.get_children():
            self.drive_tree.delete(item)
        self._drive_iids = {}
        account = self.current_account()
        inv = self._latest_inventory_csv(account) if account else None
        if not inv:
            self.status_var.set("No inventory yet — run an audit first.")
            return
        groups = {}
        try:
            with open(inv, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    path = str(row.get("path") or "").lstrip("/")
                    if not path:
                        continue
                    try:
                        size = int(row.get("size_int") or 0)
                    except (TypeError, ValueError):
                        size = 0
                    parts = path.split("/")
                    shared = str(row.get("is_owned") or "").lower() in ("false", "0")
                    if len(parts) > 1:
                        real_top = parts[0]
                        top = f"Shared: {real_top}" if shared else real_top
                    else:
                        real_top = ""
                        top = "(shared root files)" if shared else "(root files)"
                    slot = groups.setdefault(
                        top, {"count": 0, "size": 0, "kids": {}, "path": real_top})
                    slot["count"] += 1
                    slot["size"] += size
                    if len(parts) > 2:
                        kid = slot["kids"].setdefault(
                            parts[1], {"count": 0, "size": 0})
                        kid["count"] += 1
                        kid["size"] += size
        except OSError as exc:
            self.log(f"Could not read inventory: {exc}")
            return
        for i, top in enumerate(sorted(groups)):
            slot = groups[top]
            iid = f"top{i}"
            self._drive_iids[iid] = slot.get("path") or top
            self.drive_tree.insert("", "end", iid=iid, text=top,
                                   values=(f"{slot['count']:,}",
                                           human_bytes(slot["size"])))
            for j, (kid_name, kid) in enumerate(sorted(slot["kids"].items())):
                ciid = f"{iid}_{j}"
                real_top = slot.get("path") or top
                self._drive_iids[ciid] = f"{real_top}/{kid_name}" if real_top else kid_name
                self.drive_tree.insert(iid, "end", iid=ciid, text=kid_name,
                                       values=(f"{kid['count']:,}",
                                               human_bytes(kid["size"])))
        if not groups:
            self.status_var.set(
                f"Inventory for {account} has 0 files — click ↻ Re-audit & Refresh.")
            return
        self.status_var.set(
            f"Drive directory from {os.path.basename(inv)} ({account})")

    def _drive_tree_open(self, _event=None):
        sel = self.drive_tree.selection()
        if not sel:
            return
        path = getattr(self, "_drive_iids", {}).get(sel[0])
        if path:
            self.drive_root_var.set(path)

    def generate_drive_sort_plan(self):
        if not self._require_account():
            return
        account = self.current_account()
        inv = self._latest_inventory_csv(account)
        if not inv:
            messagebox.showerror(
                "Drive Manager", "No inventory CSV yet — run an audit first.")
            return
        root = self.drive_root_var.get().strip().strip("/")
        if not root:
            messagebox.showerror(
                "Drive Manager",
                "Enter a Drive folder path (or double-click the directory tree).")
            return
        pattern = DRIVE_SORT_PATTERNS.get(
            self.drive_pattern_var.get(), "category-date")
        cmd = [sys.executable, "-m", "src.drive_sort", "plan",
               "--inventory", inv, "--account", account, "--root", root,
               "--pattern", pattern]
        if self.drive_by_year_var.get():
            cmd.append("--by-year")
        if self.drive_by_month_var.get():
            cmd.append("--by-month")
        if self.drive_include_shared_var.get():
            cmd.append("--include-shared")
        self.run_command(cmd, "plan", "Generating Drive sort plan...")

    def execute_drive_sort_plan(self):
        hits = sorted(glob.glob(os.path.join(ROOT, "reports",
                                             "drive_sort_plan_*.csv")),
                      key=os.path.getmtime)
        if not hits:
            messagebox.showerror("Drive Manager",
                                 "No sort plan yet — generate one first.")
            return
        path = hits[-1]
        if not messagebox.askyesno(
                "Execute sort plan?",
                f"Apply {os.path.basename(path)}?\n\n"
                "This renames/moves Drive files (metadata only, logged "
                "for reversal). Nothing is downloaded or re-uploaded."):
            return
        cmd = [sys.executable, "-m", "src.drive_sort", "execute",
               "--plan", path, "--execute", "--confirm", "--workers", "4"]
        self.run_command(cmd, "execute", "Sorting Drive files...")

    def _analyze_shared_folder(self):
        if not self._require_account():
            return
        account = self.current_account()
        inv = self._latest_inventory_csv(account)
        if not inv:
            messagebox.showerror(
                "Drive Manager", "No inventory CSV yet — run Re-audit first.")
            return
        root = self.drive_root_var.get().strip().strip("/")
        if not root:
            messagebox.showerror(
                "Drive Manager",
                "Set the Folder (double-click it in the tree) first.")
            return
        cmd = [sys.executable, "-m", "src.shared_analysis", "plan",
               "--inventory", inv, "--account", account, "--root", root,
               "--output-dir", os.path.join(ROOT, "reports")]
        if self.drive_include_shared_var.get():
            cmd.append("--include-shared")
        if self.drive_by_year_var.get():
            cmd.append("--by-year")
        manual_dest = self.drive_manual_dest_var.get().strip().strip("/")
        if manual_dest:
            cmd += ["--manual-folder", f"{root}={manual_dest}"]
        self.run_command(cmd, "plan", "Analyzing folder + generating simplify plan...")

    def _execute_simplify_plan(self):
        hits = sorted(glob.glob(os.path.join(
            ROOT, "reports", "drive_simplify_plan_*.csv")),
            key=os.path.getmtime)
        if not hits:
            messagebox.showerror("Drive Manager",
                                 "No simplify plan yet — generate one first.")
            return
        path = hits[-1]
        if not messagebox.askyesno(
                "Execute simplify plan?",
                f"Apply {os.path.basename(path)}?\n\n"
                "Metadata-only rename/move/trash with capability checks; "
                "every action is written to an undo log."):
            return
        cmd = [sys.executable, "-m", "src.shared_analysis", "execute",
               "--plan", path, "--execute", "--confirm", "--workers", "4"]
        if self.drive_upload_report_var.get():
            cmd.append("--upload-report")
        self.run_command(cmd, "execute", "Simplifying Drive folder...")

    def _compress_drive_videos(self):
        if not self._require_account():
            return
        account = self.current_account()
        root = self.drive_root_var.get().strip().strip("/")
        if not root:
            messagebox.showerror(
                "Drive Manager",
                "Set the Folder (double-click it in the tree) first.")
            return
        inv = self._latest_inventory_csv(account)
        if not inv:
            messagebox.showerror(
                "Drive Manager", "No inventory CSV yet — run Re-audit first.")
            return
        from src.drive_compress import list_folder_videos
        with open(inv, newline="", encoding="utf-8") as f:
            inv_rows = list(csv.DictReader(f))
        videos = list_folder_videos(inv_rows, account, root)
        if not videos:
            messagebox.showinfo(
                "Drive Manager", f"No videos found under {root} in the inventory.")
            return

        dlg = tk.Toplevel(self.root)
        dlg.title(f"Compress videos — {root}")
        dlg.geometry("820x520")
        try:
            dlg.transient(self.root)
        except Exception:
            pass
        frame = ttk.Frame(dlg, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Tick videos to compress (downloads, transcodes, re-uploads):",
                  style="Muted.TLabel").pack(anchor="w", pady=(0, 6))
        tree = ttk.Treeview(frame, columns=("sel", "name", "size", "date"),
                            show="headings", selectmode="none", height=14)
        tree.heading("sel", text="")
        tree.heading("name", text="File")
        tree.heading("size", text="Size")
        tree.heading("date", text="Date")
        tree.column("sel", width=40, anchor="center")
        tree.column("name", width=520)
        tree.column("size", width=110, anchor="e")
        tree.column("date", width=110)
        tree.pack(fill="both", expand=True)
        state = {}
        for i, r in enumerate(videos):
            iid = str(i)
            state[iid] = True
            tree.insert("", "end", iid=iid, text="",
                        values=("☑", r.get("path") or r.get("name") or "",
                                human_bytes(r.get("size_int") or 0),
                                str(r.get("createdTime") or "")[:10]))

        def _toggle(event):
            iid = tree.identify_row(event.y)
            if not iid:
                return
            state[iid] = not state.get(iid, True)
            vals = list(tree.item(iid, "values"))
            vals[0] = "☑" if state[iid] else "☐"
            tree.item(iid, values=vals)

        tree.bind("<Button-1>", _toggle)
        mode_var = tk.StringVar(value="Keep both (compressed copy alongside)")
        mrow = ttk.Frame(frame)
        mrow.pack(fill="x", pady=(8, 0))
        ttk.Label(mrow, text="After compressing:").pack(side="left", padx=4)
        ttk.Combobox(mrow, textvariable=mode_var, width=34, state="readonly",
                     values=["Keep both (compressed copy alongside)",
                             "Replace original (trash after verified upload)"]).pack(
                                 side="left", padx=4)
        ttk.Button(mrow, text="Select all", command=lambda: _set_all(True)).pack(
            side="left", padx=4)
        ttk.Button(mrow, text="Select none", command=lambda: _set_all(False)).pack(
            side="left", padx=4)

        def _set_all(on):
            for iid in state:
                state[iid] = on
                vals = list(tree.item(iid, "values"))
                vals[0] = "☑" if on else "☐"
                tree.item(iid, values=vals)

        def _go():
            chosen = [videos[int(iid)] for iid, on in state.items() if on]
            if not chosen:
                messagebox.showwarning("Drive Manager",
                                       "Tick at least one video first.", parent=dlg)
                return
            mode = "replace" if mode_var.get().startswith("Replace") else "keep"
            if not messagebox.askyesno(
                    "Compress Drive videos?",
                    f"{len(chosen)} video(s) from {root} will be downloaded, "
                    f"transcoded and uploaded "
                    f"({'replacing originals' if mode == 'replace' else 'as __compressed copies'}).",
                    parent=dlg):
                return
            ids_path = os.path.join(
                ROOT, "reports",
                f"drive_compress_selected_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
            with open(ids_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(
                    f, fieldnames=["file_id", "name", "path", "parents", "size_int"])
                writer.writeheader()
                for r in chosen:
                    writer.writerow({
                        "file_id": r.get("id") or "", "name": r.get("name") or "",
                        "path": r.get("path") or "", "parents": r.get("parents") or "",
                        "size_int": r.get("size_int") or ""})
            crf, max_height = RINGO_COMPRESS_PRESETS.get(
                self.ringo_compress_var.get(),
                RINGO_COMPRESS_PRESETS["Smallest (recommended)"])
            cmd = [sys.executable, "-m", "src.drive_compress",
                   "--account", account, "--ids-file", ids_path,
                   "--mode", mode, "--crf", str(crf),
                   "--max-height", str(max_height),
                   "--encoder", str(self.ringo_encoder_var.get()).split()[0].lower(),
                   "--workers", "2"]
            dlg.destroy()
            self.run_command(cmd, "execute", "Compressing Drive videos...")

        brow = ttk.Frame(frame)
        brow.pack(fill="x", pady=(8, 0))
        ttk.Button(brow, text="Compress Selected", command=_go,
                   style="Accent.TButton").pack(side="left", padx=4)
        ttk.Button(brow, text="Cancel", command=dlg.destroy).pack(side="left", padx=4)

    def _plan_unsorted(self):
        if not self._require_account():
            return
        account = self.current_account()
        inv = self._latest_inventory_csv(account)
        if not inv:
            messagebox.showerror(
                "Drive Manager", "No inventory CSV yet — run Re-audit first.")
            return
        cmd = [sys.executable, "-m", "src.shared_analysis", "unsorted-plan",
               "--inventory", inv, "--account", account,
               "--root", "Share/Unsorted",
               "--output-dir", os.path.join(ROOT, "reports")]
        self.run_command(cmd, "plan", "Planning Unsorted placement...")

    def _execute_unsorted_plan(self):
        hits = sorted(glob.glob(os.path.join(
            ROOT, "reports", "drive_unsorted_plan_*.csv")),
            key=os.path.getmtime)
        if not hits:
            messagebox.showerror("Drive Manager",
                                 "No Unsorted plan yet — generate one first.")
            return
        path = hits[-1]
        if not messagebox.askyesno(
                "Execute Unsorted placement?",
                f"Apply {os.path.basename(path)}?\n\n"
                "Moves files from Share/Unsorted into their organized "
                "folders and trashes exact-duplicate copies (undo-logged, "
                "recoverable from Trash). _Review stays put."):
            return
        cmd = [sys.executable, "-m", "src.shared_analysis", "execute",
               "--plan", path, "--execute", "--confirm", "--workers", "4"]
        if self.drive_upload_report_var.get():
            cmd.append("--upload-report")
        self.run_command(cmd, "execute", "Placing Unsorted files...")

    def _build_log_pane(self):
        bottom = ttk.Frame(self.root, padding=(8, 0, 8, 8))
        bottom.pack(fill="both", expand=False)
        self.progress = ttk.Progressbar(bottom, mode="indeterminate")
        self.progress.pack(fill="x", pady=(0, 4))
        ttk.Label(bottom, textvariable=self.status_var).pack(anchor="w")
        frame = ttk.LabelFrame(bottom, text="Output", padding=4)
        frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(frame, height=9, wrap="word", state="disabled",
                                bg=CONSOLE_BG, fg=CONSOLE_FG,
                                insertbackground=CONSOLE_FG, font=FONT_MONO,
                                highlightthickness=1, highlightcolor="#313844")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    # ---- helpers ----------------------------------------------------
    def log(self, msg):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def current_account(self):
        return self.account_var.get().strip()

    def _require_account(self):
        if not self.current_account():
            messagebox.showerror("Drive Manager", "No account selected - add one first.")
            return False
        return True

    def refresh_accounts(self, select=None):
        registry = load_registry(
            accounts_path=os.path.join(ROOT, "accounts.yaml"),
            config_path=os.path.join(ROOT, "config.yaml"),
        )
        names = list(registry)
        self.account_combo.configure(values=names)
        ringo_values = ["(routing rules)"] + names
        current_ringo = self.ringo_account_var.get()
        self.ringo_account_combo.configure(values=ringo_values)
        if current_ringo not in ringo_values:
            self.ringo_account_var.set("(routing rules)")
        if select and select in names:
            self.account_var.set(select)
        elif self.account_var.get() not in names:
            self.account_var.set(names[0] if names else "")
        self._on_account_changed()

    def _on_account_changed(self):
        if not self.current_account():
            self.email_var.set("No accounts yet - use 'Add account...' to add one.")
            self.usage_var.set("")
            self.last_audit_var.set("")
            self.plan_files, self.log_files = [], []
            self.plan_combo.configure(values=[])
            self.log_combo.configure(values=[])
            self.plan_csv_var.set("")
            self.log_csv_var.set("")
            for item in self.tree.get_children():
                self.tree.delete(item)
            return
        self.email_var.set("(quota not loaded)")
        self.usage_var.set("")
        self.refresh_plan_csvs()
        self.refresh_logs()
        self.refresh_quota()
        self.refresh_last_audit()
        self.refresh_routing_table()

    def refresh_last_audit(self):
        """Monthly-audit reminder from the newest inventory cache mtime."""
        import time as _time

        account = self.current_account()
        if not account:
            self.last_audit_var.set("")
            return
        hits = _sorted(os.path.join("reports", account, "inventory_*.json"))
        if account == "main":
            hits += _sorted(os.path.join("reports", "inventory_*.json"))
        if not hits:
            self.last_audit_var.set("Last audit: never (run a monthly audit)")
            return
        mtime = max(os.path.getmtime(p) for p in hits)
        days = int((_time.time() - mtime) // 86400)
        when = _time.strftime("%Y-%m-%d", _time.localtime(mtime))
        due = " - monthly audit due" if days >= self.audit_reminder_days else ""
        self.last_audit_var.set(f"Last audit: {when} ({days} days ago){due}")

    def refresh_plan_csvs(self, select_path=None):
        if not self.current_account():
            self.plan_files = []
            self.plan_combo.configure(values=[])
            self.plan_csv_var.set("")
            return
        self.plan_files = list_plan_csvs(self.current_account())
        self.plan_combo.configure(values=[os.path.basename(p) for p in self.plan_files])
        if select_path and select_path in self.plan_files:
            self.plan_csv_var.set(os.path.basename(select_path))
        elif self.plan_files:
            self.plan_csv_var.set(os.path.basename(self.plan_files[-1]))
        else:
            self.plan_csv_var.set("")
        if self.plan_files:
            self.load_preview()

    def refresh_logs(self, select_path=None):
        if not self.current_account():
            self.log_files = []
            self.log_combo.configure(values=[])
            self.log_csv_var.set("")
            return
        self.log_files = list_apply_logs(self.current_account())
        self.log_combo.configure(values=[os.path.basename(p) for p in self.log_files])
        if select_path and select_path in self.log_files:
            self.log_csv_var.set(os.path.basename(select_path))
        elif self.log_files:
            self.log_csv_var.set(os.path.basename(self.log_files[-1]))
        else:
            self.log_csv_var.set("")

    def selected_plan_path(self):
        name = self.plan_csv_var.get().strip()
        for path in self.plan_files:
            if os.path.basename(path) == name:
                return path
        return None

    def selected_log_path(self):
        name = self.log_csv_var.get().strip()
        for path in self.log_files:
            if os.path.basename(path) == name:
                return path
        return None

    # ---- quota (background thread, never opens a browser) ----------
    def refresh_quota(self):
        account = self.current_account()
        if not account:
            self.email_var.set("No accounts yet - use 'Add account...' to add one.")
            self.usage_var.set("")
            return
        try:
            registry = load_registry(
                accounts_path=os.path.join(ROOT, "accounts.yaml"),
                config_path=os.path.join(ROOT, "config.yaml"),
            )
            _, token_path = resolve_paths(account, registry)
        except Exception as exc:
            self.email_var.set(f"Account error: {exc}")
            return
        token_abs = token_path if os.path.isabs(token_path) else os.path.join(ROOT, token_path)
        if not os.path.exists(token_abs):
            self.email_var.set("Not authorized yet - run the audit once to approve access.")
            self.usage_var.set("")
            return

        def worker():
            try:
                from src.auth import READONLY_SCOPE, get_service_for_account
                from src.inventory import _human_size, fetch_about

                service = get_service_for_account(
                    account, scopes=[READONLY_SCOPE],
                    accounts_path=os.path.join(ROOT, "accounts.yaml"),
                    config_path=os.path.join(ROOT, "config.yaml"),
                )
                email, quota = fetch_about(service)
                self.messages.put(("quota", (email, quota)))
            except Exception as exc:  # noqa: BLE001 - shown in the GUI
                self.messages.put(("quota_error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    # ---- subprocess engine -----------------------------------------
    def run_command(self, cmd, kind, label):
        if self.proc is not None and self.proc.poll() is None:
            messagebox.showinfo("Drive Manager", "Another operation is still running.")
            return
        self._running_kind = kind
        self.status_var.set(label)
        self.log("$ " + " ".join(cmd))
        self.cancel_btn.configure(state="normal")
        self.progress.start(12)
        self.proc = subprocess.Popen(
            cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )
        threading.Thread(target=self._pump_output, args=(self.proc.stdout, kind),
                         daemon=True).start()

    def run_command_sequence(self, commands, kind, label):
        """Run commands one after another (used by the 'ALL plans' actions)."""
        if not commands:
            return
        if self.proc is not None and self.proc.poll() is None:
            messagebox.showinfo("Drive Manager", "Another operation is still running.")
            return
        self._pending_commands = list(commands[1:])
        self._sequence_label = label
        self._sequence_total = len(commands)
        self._sequence_done = 0
        self.run_command(commands[0], kind, f"{label} (1/{len(commands)})")

    def _pump_output(self, stream, kind):
        try:
            for line in stream:
                self.messages.put(("out", line.rstrip("\n")))
        finally:
            self.messages.put(("done", kind))

    def _poll_messages(self):
        try:
            while True:
                kind, payload = self.messages.get_nowait()
                if kind == "out":
                    self.log(payload)
                elif kind == "quota":
                    email, quota = payload
                    from src.inventory import _human_size

                    self.email_var.set(email or "(unknown user)")
                    if quota:
                        def _gb(key):
                            try:
                                return _human_size(int(quota.get(key)))
                            except Exception:
                                return "?"

                        self.usage_var.set(
                            f"Used {_gb('usage')} of {_gb('limit')} "
                            f"(in Drive: {_gb('usageInDrive')}, in Trash: {_gb('usageInDriveTrash')})"
                        )
                elif kind == "quota_error":
                    self.email_var.set(f"Quota unavailable: {payload}")
                elif kind == "done":
                    self._on_command_done(payload)
        except queue.Empty:
            pass
        self.root.after(120, self._poll_messages)

    def _on_command_done(self, kind):
        self._sequence_done += 1
        if self._pending_commands:
            nxt = self._pending_commands.pop(0)
            self.log(f"--- next ({self._sequence_done + 1}/{self._sequence_total}) ---")
            self.run_command(
                nxt, kind,
                f"{self._sequence_label} ({self._sequence_done + 1}/{self._sequence_total})",
            )
            return
        self.progress.stop()
        self.cancel_btn.configure(state="disabled")
        self.proc = None
        self._sequence_done = 0
        self._sequence_total = 0
        self.status_var.set("Ready")
        if kind == "audit":
            self.refresh_quota()
            self.refresh_last_audit()
        elif kind == "audit_all":
            self.refresh_accounts()
        elif kind in ("plan", "plan_all"):
            self.refresh_plan_csvs()
        elif kind in ("execute", "execute_all", "undo"):
            self.refresh_logs()
        elif kind == "ringo_organize":
            self.refresh_ringo_status()
        elif kind == "ringo_flow":
            self.refresh_ringo_status()
            self.refresh_plan_csvs()
        elif kind == "drive_audit":
            self.refresh_last_audit()
            self.refresh_drive_tree()

    def cancel_run(self):
        self._pending_commands = []
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            self.log("Cancellation requested...")

    # ---- actions -----------------------------------------------------
    def audit_all_accounts(self):
        """One-click monthly audit: inventory every registered account."""
        registry = load_registry(
            accounts_path=os.path.join(ROOT, "accounts.yaml"),
            config_path=os.path.join(ROOT, "config.yaml"),
        )
        names = list(registry)
        if not names:
            messagebox.showerror("Drive Manager", "No accounts registered.")
            return
        commands = [[sys.executable, "-m", "src.inventory", "--account", name]
                    for name in names]
        self.run_command_sequence(commands, "audit_all",
                                  f"Auditing all accounts ({len(names)})")

    def run_audit(self):
        if not self._require_account():
            return
        account = self.current_account()
        self.run_command(
            [sys.executable, "-m", "src.inventory", "--account", account],
            "audit", f"Running read-only audit for {account}...",
        )

    def generate_plan(self):
        if not self._require_account():
            return
        account = self.current_account()
        latest = find_latest_inventory(account)
        if not latest:
            messagebox.showerror(
                "Drive Manager",
                f"No inventory cache for '{account}' yet. Run the audit first.",
            )
            return
        module, _prefix = PLAN_TYPES[self.plan_type_var.get()]
        self.run_command(
            [sys.executable, "-m", module,
             "--input-json", latest,
             "--output-dir", account_reports_dir(account)],
            "plan", f"Generating {self.plan_type_var.get()} plan...",
        )

    def generate_all_plans(self):
        """Generate every plan type (one subprocess each, in order)."""
        if not self._require_account():
            return
        account = self.current_account()
        latest = find_latest_inventory(account)
        if not latest:
            messagebox.showerror(
                "Drive Manager",
                f"No inventory cache for '{account}' yet. Run the audit first.",
            )
            return
        commands = [
            [sys.executable, "-m", module,
             "--input-json", latest,
             "--output-dir", account_reports_dir(account)]
            for module, _prefix in PLAN_TYPES.values()
        ]
        self.run_command_sequence(commands, "plan_all", "Generating all plans")

    def execute_all_plans(self):
        """Execute the newest plan of every type, sequentially.

        Each plan is still live re-verified by src.apply, so rows made
        moot by an earlier plan (already trashed/moved) are skipped.
        """
        if not self._require_account():
            return
        account = self.current_account()
        self.refresh_plan_csvs()
        chosen = []
        for _label, (_module, prefix) in PLAN_TYPES.items():
            candidates = [p for p in self.plan_files
                          if os.path.basename(p).startswith(prefix)]
            if candidates:
                chosen.append(max(candidates, key=os.path.basename))
        if not chosen:
            messagebox.showerror(
                "Drive Manager",
                "No plan CSVs found for this account. Generate plans first.",
            )
            return

        def _row_count(path):
            try:
                with open(path, newline="", encoding="utf-8") as f:
                    return sum(1 for _ in csv.DictReader(f))
            except Exception:
                return "?"

        listing = "\n".join(
            f"  {os.path.basename(p)} ({_row_count(p)} rows)" for p in chosen)
        if not messagebox.askyesno(
            "Confirm execute ALL plans",
            f"Execute {len(chosen)} plans for account '{account}'?\n\n{listing}\n\n"
            "They run sequentially; every row is re-verified live first, and "
            "rows already handled by an earlier plan are skipped. Trashed "
            "items are recoverable for ~30 days via Undo.",
        ):
            return
        commands = [
            [sys.executable, "-m", "src.apply",
             "--account", account,
             "--plan", path,
             "--log-dir", account_logs_dir(account),
             "--execute", "--confirm"]
            for path in chosen
        ]
        self.run_command_sequence(commands, "execute_all", "Executing all plans")

    def generate_routing_plan(self):
        """Cross-account routing plan from all accounts' inventory caches."""
        self.run_command(
            [sys.executable, "-m", "src.routing"],
            "plan", "Generating routing plan (all accounts)...",
        )

    def execute_routing_plan(self, path=None):
        path = path or find_latest_transfer_plan()
        if not path:
            messagebox.showerror(
                "Drive Manager",
                "No routing transfer plan found. Generate one first.",
            )
            return
        if not messagebox.askyesno(
            "Confirm execute routing plan",
            f"Execute routing transfer plan?\n\n{path}\n\n"
            "Every row is re-verified live; cross-account copies are verified "
            "by size/md5 before any source is trashed. Undo via the Undo tab "
            "(transfer logs).",
        ):
            return
        self.run_command(
            [sys.executable, "-m", "src.transfers",
             "--plan", path, "--execute", "--confirm"],
            "execute", "Executing routing plan...",
        )

    # ---- Ringo tab ---------------------------------------------------
    def _browse_ringo_dir(self):
        chosen = filedialog.askdirectory(title="Ringo project folder")
        if chosen:
            self.ringo_dir_var.set(chosen)
            self.ringo_sorted_var.set(detect_sorted_dir(chosen))
            self.refresh_ringo_status()

    def _browse_ringo_input(self):
        chosen = filedialog.askdirectory(title="Screenshots input folder")
        if chosen:
            self.ringo_input_var.set(chosen)

    def _browse_ringo_sorted(self):
        chosen = filedialog.askdirectory(title="Sorted output folder")
        if chosen:
            self.ringo_sorted_var.set(chosen)
            self.refresh_ringo_status()

    def refresh_ringo_status(self):
        ringo_dir = self.ringo_dir_var.get().strip()
        sorted_dir = self.ringo_sorted_var.get().strip()
        if not ringo_dir or not os.path.exists(os.path.join(ringo_dir, "organize.py")):
            self.ringo_status_var.set(
                f"Ringo project not found at: {ringo_dir or '(none)'} - browse to it.")
            return
        if not sorted_dir or not os.path.isdir(sorted_dir):
            self.ringo_status_var.set(f"Sorted output not created yet: {sorted_dir}")
            return
        entries = scan_sorted(sorted_dir)
        if not entries:
            self.ringo_status_var.set(f"No category files under {sorted_dir} yet.")
            return
        from src.inventory import _human_size

        counts, sizes = summarize_scan(entries)
        total = sum(sizes.values())
        detail = ", ".join(f"{k}={counts[k]}" for k in sorted(counts))
        self.ringo_status_var.set(
            f"{sorted_dir}: {len(entries)} files, {_human_size(total)} ({detail})")

    def _ringo_paths_or_error(self):
        ringo_dir = self.ringo_dir_var.get().strip()
        input_dir = self.ringo_input_var.get().strip()
        sorted_dir = self.ringo_sorted_var.get().strip() or os.path.join(ringo_dir, "sorted")
        if not ringo_dir or not os.path.exists(os.path.join(ringo_dir, "organize.py")):
            messagebox.showerror("Drive Manager",
                                 "Ringo project (organize.py) not found - browse to it.")
            return None
        if not input_dir or not os.path.isdir(input_dir):
            messagebox.showerror("Drive Manager",
                                 "Choose an existing screenshots input folder.")
            return None
        return ringo_dir, input_dir, sorted_dir

    def _organize_cmd(self, ringo_dir, input_dir, sorted_dir):
        return build_organize_command(
            ringo_dir, input_dir, sorted_dir,
            backend=self.ringo_backend_var.get(), ocr=bool(self.ringo_ocr_var.get()))

    def _bridge_plan_cmd(self, ringo_dir, sorted_dir):
        cmd = [sys.executable, "-m", "src.ringo_bridge", "plan",
               "--ringo-dir", ringo_dir, "--sorted-dir", sorted_dir,
               "--output-dir", os.path.join(ROOT, "reports")]
        account = self.ringo_account_var.get().strip()
        if account and account != "(routing rules)":
            cmd += ["--target-account", account]
        return cmd

    def run_ringo_organize(self):
        paths = self._ringo_paths_or_error()
        if not paths:
            return
        self.run_command(self._organize_cmd(*paths), "ringo_organize",
                         "Running Ringo organizer...")

    def organize_and_plan(self):
        paths = self._ringo_paths_or_error()
        if not paths:
            return
        ringo_dir, _input, sorted_dir = paths
        self.run_command_sequence(
            [self._organize_cmd(*paths), self._bridge_plan_cmd(ringo_dir, sorted_dir)],
            "ringo_flow", "Ringo organize + upload plan")

    def generate_bridge_plan(self):
        ringo_dir = self.ringo_dir_var.get().strip()
        sorted_dir = self.ringo_sorted_var.get().strip()
        if not sorted_dir or not os.path.isdir(sorted_dir):
            messagebox.showerror("Drive Manager",
                                 "Sorted output folder does not exist yet - "
                                 "run the Ringo organizer first.")
            return
        self.run_command(self._bridge_plan_cmd(ringo_dir, sorted_dir), "plan",
                         "Generating Ringo upload plan...")

    def _bridge_compress_flags(self):
        crf, max_height = RINGO_COMPRESS_PRESETS.get(
            self.ringo_compress_var.get(),
            RINGO_COMPRESS_PRESETS["Smallest (recommended)"])
        enc = str(self.ringo_encoder_var.get() or "Auto").split()[0].lower()
        if enc not in ("auto", "gpu", "cpu"):
            enc = "auto"
        return ["--crf", str(crf), "--max-height", str(max_height),
                "--encoder", enc, "--preset", "medium"]

    def _reaudit_drive_tree(self):
        if not self._require_account():
            return
        self.run_command(
            [sys.executable, "-m", "src.inventory",
             "--account", self.current_account()],
            "drive_audit", "Re-auditing Drive (refreshes the directory tree)...")

    def execute_bridge_plan(self, path=None):
        path = path or find_latest_bridge_plan()
        if not path:
            messagebox.showerror("Drive Manager",
                                 "No Ringo upload plan found. Generate one first.")
            return
        if not messagebox.askyesno(
            "Confirm Ringo upload",
            f"Upload planned files?\n\n{path}\n\n"
            "Files already on Drive (same name+size in the target folder) are "
            "skipped. Local files are never moved or deleted.",
        ):
            return
        cmd = [sys.executable, "-m", "src.ringo_bridge", "upload",
               "--plan", path, "--execute", "--confirm"] + self._bridge_compress_flags()
        if self.ringo_dedupe_var.get():
            cmd.append("--dedupe-by-md5")
        self.run_command(cmd, "execute", "Uploading Ringo files...")

    def execute_shortcut_plan(self, path):
        if not messagebox.askyesno(
            "Confirm shortcut mirrors",
            f"Create shared-folder shortcut mirrors?\n\n{path}\n\n"
            "Shortcuts already mirroring a folder are skipped; originals "
            "are never touched.",
        ):
            return
        self.run_command(
            [sys.executable, "-m", "src.shortcuts", "--plan", path,
             "--execute", "--confirm"],
            "execute", "Creating shortcut mirrors...",
        )

    # ---- Routing tab ---------------------------------------------------
    def _routing_path(self):
        return os.path.join(ROOT, "routing.yaml")

    def refresh_routing_table(self):
        cfg = load_routing_config(self._routing_path())
        self.route_overrides = [dict(o) for o in cfg.get("overrides") or []]
        for item in self.route_tree.get_children():
            self.route_tree.delete(item)
        for i, o in enumerate(self.route_overrides):
            self.route_tree.insert("", "end", iid=str(i), values=[
                o.get("folder") or o.get("source_folder") or "",
                o.get("target_account") or "",
                o.get("target_folder") or "",
                o.get("action") or "copy",
            ])
        registry = load_registry(
            accounts_path=os.path.join(ROOT, "accounts.yaml"),
            config_path=os.path.join(ROOT, "config.yaml"))
        values = list(registry) + ["largest_free"]
        self.route_account_combo.configure(values=values)
        if self.route_account_var.get() not in values:
            self.route_account_var.set(values[0] if values else "main")

    def _fill_override_form(self):
        sel = self.route_tree.selection()
        if not sel:
            return
        try:
            o = self.route_overrides[int(sel[0])]
        except (ValueError, IndexError):
            return
        self.route_folder_var.set(o.get("folder") or o.get("source_folder") or "")
        self.route_account_var.set(o.get("target_account") or self.route_account_var.get())
        self.route_target_var.set(o.get("target_folder") or "")
        self.route_action_var.set(o.get("action") or "copy")

    def _save_routing_overrides(self):
        rules = load_routing_config(self._routing_path()).get("rules") or []
        save_routing_config(self._routing_path(), rules, self.route_overrides)
        self.refresh_routing_table()

    def save_override(self):
        folder = self.route_folder_var.get().strip()
        account = self.route_account_var.get().strip()
        target = self.route_target_var.get().strip()
        action = self.route_action_var.get().strip() or "copy"
        if not folder or not account or not target:
            messagebox.showerror("Drive Manager",
                                 "Source folder, account, and target folder are all required.")
            return
        entry = {"folder": folder, "target_account": account,
                 "target_folder": target, "action": action}
        for i, o in enumerate(self.route_overrides):
            if str(o.get("folder") or o.get("source_folder") or "").lower() == folder.lower():
                self.route_overrides[i] = entry
                break
        else:
            self.route_overrides.append(entry)
        self._save_routing_overrides()
        self.log(f"Routing override saved: {folder} -> [{account}] {target}/ ({action})")

    def delete_override(self):
        sel = self.route_tree.selection()
        if not sel:
            messagebox.showinfo("Drive Manager", "Select an override row first.")
            return
        folder = self.route_overrides[int(sel[0])].get("folder")
        if not messagebox.askyesno("Drive Manager",
                                   f"Delete routing override for '{folder}'?"):
            return
        del self.route_overrides[int(sel[0])]
        self._save_routing_overrides()
        self.route_folder_var.set("")
        self.route_target_var.set("")
        self.log(f"Routing override deleted: {folder}")

    def add_local_folder(self):
        chosen = filedialog.askdirectory(title="Local folder to upload")
        if chosen and chosen not in self.local_inputs:
            self.local_inputs.append(chosen)
            self.local_list.insert("end", chosen)

    def add_local_files(self):
        chosen = filedialog.askopenfilenames(title="Local files to upload")
        for path in chosen or ():
            if path not in self.local_inputs:
                self.local_inputs.append(path)
                self.local_list.insert("end", path)

    def remove_local_selected(self):
        for idx in sorted(self.local_list.curselection(), reverse=True):
            del self.local_inputs[idx]
            self.local_list.delete(idx)

    def clear_local_inputs(self):
        self.local_inputs = []
        self.local_list.delete(0, "end")

    def generate_local_plan(self):
        if not self.local_inputs:
            messagebox.showerror("Drive Manager",
                                 "Add at least one local file or folder first.")
            return
        cmd = [sys.executable, "-m", "src.local_upload",
               "--output-dir", os.path.join(ROOT, "reports")]
        for path in self.local_inputs:
            cmd += ["--input", path]
        if self.local_by_year_var.get():
            cmd.append("--by-year")
        if self.local_by_month_var.get():
            cmd.append("--by-month")
        _dest = self.local_target_var.get().strip()
        if _dest:
            cmd += ["--target-folder", _dest]
            if self.current_account():
                cmd += ["--target-account", self.current_account()]
        self.run_command(cmd, "plan", "Generating local upload plan...")

    def execute_local_plan(self, path=None):
        path = path or find_latest_local_plan()
        if not path:
            messagebox.showerror("Drive Manager",
                                 "No local upload plan found. Generate one first.")
            return
        if not messagebox.askyesno(
            "Confirm local upload",
            f"Upload planned local files?\n\n{path}\n\n"
            "Verified copies only; your PC originals stay put and the folder "
            "tree is preserved under each destination.",
        ):
            return
        cmd = [sys.executable, "-m", "src.local_upload", "--plan", path,
               "--execute", "--confirm"] + self._bridge_compress_flags()
        if self.local_dedupe_var.get():
            cmd.append("--dedupe-by-md5")
        self.run_command(cmd, "execute", "Uploading local files...")

    def load_preview(self):
        path = self.selected_plan_path()
        for item in self.tree.get_children():
            self.tree.delete(item)
        if not path:
            return
        try:
            with open(path, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                fields = reader.fieldnames or []
                rows = list(reader)
        except Exception as exc:  # noqa: BLE001
            self.log(f"Could not read {path}: {exc}")
            return
        cols = [f"c{i}" for i in range(len(fields))]
        self.tree.configure(columns=cols)
        for col, name in zip(cols, fields):
            self.tree.heading(col, text=name)
            self.tree.column(col, width=110, anchor="w")
        for row in rows[:1000]:
            self.tree.insert("", "end", values=[row.get(name, "") for name in fields])
        self.status_var.set(f"Preview: {os.path.basename(path)} ({len(rows)} rows)")

    def execute_plan(self):
        if not self._require_account():
            return
        path = self.selected_plan_path()
        if not path:
            messagebox.showerror("Drive Manager", "Select a plan CSV first.")
            return
        account = self.current_account()
        if os.path.basename(path).startswith("local_upload_plan_"):
            self.execute_local_plan(path)
            return
        if os.path.basename(path).startswith("shortcuts_plan_"):
            self.execute_shortcut_plan(path)
            return
        if os.path.basename(path).startswith("ringo_upload_plan_"):
            self.execute_bridge_plan(path)
            return
        if os.path.basename(path).startswith("transfer_plan_"):
            self.execute_routing_plan(path)
            return
        if not messagebox.askyesno(
            "Confirm execute",
            f"Execute plan for account '{account}'?\n\n{path}\n\n"
            "Every row is re-verified live first; nothing unverified is touched. "
            "Trashed items are recoverable for ~30 days via Undo.",
        ):
            return
        self.run_command(
            [sys.executable, "-m", "src.apply",
             "--account", account,
             "--plan", path,
             "--log-dir", account_logs_dir(account),
             "--execute", "--confirm"],
            "execute", "Executing plan...",
        )

    def undo_selected(self):
        if not self._require_account():
            return
        path = self.selected_log_path()
        if not path:
            messagebox.showerror("Drive Manager", "Select an apply log first.")
            return
        if not messagebox.askyesno(
            "Confirm undo", f"Undo apply run?\n\n{path}"
        ):
            return
        self.run_command(
            [sys.executable, "-m", "src.undo",
             "--account", self.current_account(),
             "--log", path, "--execute", "--confirm"],
            "undo", "Undoing apply run...",
        )

    def account_settings(self):
        """Rename / edit paths / delete the selected account.

        Renaming only changes the registry name - credential and token
        files keep their names/paths. Deleting unregisters the account
        but leaves its files and reports/logs/<account>/ on disk.
        """
        if not self._require_account():
            return
        original = self.current_account()
        accounts_path = os.path.join(ROOT, "accounts.yaml")
        config_path = os.path.join(ROOT, "config.yaml")
        try:
            entry = get_account(
                original, load_registry(accounts_path=accounts_path, config_path=config_path))
        except UnknownAccountError as exc:
            messagebox.showerror("Drive Manager", str(exc))
            return

        dialog = tk.Toplevel(self.root)
        dialog.title(f"Account settings - {original}")
        dialog.transient(self.root)
        name_var = tk.StringVar(value=original)
        label_var = tk.StringVar(value=entry.get("label") or original)
        cred_var = tk.StringVar(value=entry["credentials_path"])
        token_var = tk.StringVar(value=entry["token_path"])

        def browse_cred():
            chosen = filedialog.askopenfilename(
                title="Choose credentials JSON",
                filetypes=[("JSON", "*.json"), ("All files", "*.*")])
            if chosen:
                cred_var.set(chosen)

        def browse_token():
            chosen = filedialog.asksaveasfilename(
                title="Token file (created by the audit if missing)",
                defaultextension=".json",
                filetypes=[("JSON", "*.json"), ("All files", "*.*")])
            if chosen:
                token_var.set(chosen)

        fields = [
            ("Account name:", name_var, None),
            ("Label:", label_var, None),
            ("credentials JSON:", cred_var, browse_cred),
            ("token path:", token_var, browse_token),
        ]
        for row, (label, var, browse) in enumerate(fields):
            ttk.Label(dialog, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=6)
            ttk.Entry(dialog, textvariable=var, width=46).grid(row=row, column=1, padx=8)
            if browse:
                ttk.Button(dialog, text="Browse...", command=browse).grid(row=row, column=2, padx=8)

        def save():
            new_name = name_var.get().strip()
            creds = cred_var.get().strip()
            token = token_var.get().strip()
            label = label_var.get().strip()
            if creds and not os.path.exists(
                    creds if os.path.isabs(creds) else os.path.join(ROOT, creds)):
                messagebox.showerror("Drive Manager", "credentials JSON does not exist.")
                return
            try:
                target = original
                if new_name != original:
                    rename_account(original, new_name,
                                   accounts_path=accounts_path, config_path=config_path)
                    target = new_name
                update_account(target, credentials_path=creds or None,
                               token_path=token or None, label=label or None,
                               accounts_path=accounts_path, config_path=config_path)
            except (ValueError, UnknownAccountError) as exc:
                messagebox.showerror("Drive Manager", str(exc))
                return
            dialog.destroy()
            self.refresh_accounts(select=target)
            self.log(f"Account settings saved for '{target}'.")

        def delete():
            if not messagebox.askyesno(
                "Delete account",
                f"Remove account '{original}' from the registry?\n\n"
                "Its credential/token files and reports/logs are NOT deleted.",
            ):
                return
            try:
                delete_account(original, accounts_path=accounts_path, config_path=config_path)
            except UnknownAccountError as exc:
                messagebox.showerror("Drive Manager", str(exc))
                return
            dialog.destroy()
            self.refresh_accounts()
            self.log(f"Account '{original}' removed from the registry (files kept).")

        btn_row = ttk.Frame(dialog)
        btn_row.grid(row=len(fields), column=0, columnspan=3, sticky="ew", padx=8, pady=10)
        ttk.Button(btn_row, text="Save settings", command=save).pack(side="right")
        ttk.Button(btn_row, text="Cancel", command=dialog.destroy).pack(side="right", padx=6)
        ttk.Button(btn_row, text="Delete account...", command=delete).pack(side="left")

    def add_account(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Add Google account")
        dialog.transient(self.root)
        name_var = tk.StringVar()
        cred_var = tk.StringVar()
        token_var = tk.StringVar()

        ttk.Label(dialog, text="Account name (e.g. frickkun):").grid(row=0, column=0, sticky="w", padx=8, pady=6)
        ttk.Entry(dialog, textvariable=name_var, width=44).grid(row=0, column=1, padx=8)
        ttk.Label(dialog, text="credentials JSON:").grid(row=1, column=0, sticky="w", padx=8, pady=6)
        ttk.Entry(dialog, textvariable=cred_var, width=44).grid(row=1, column=1, padx=8)
        ttk.Button(
            dialog, text="Browse...",
            command=lambda: cred_var.set(filedialog.askopenfilename(
                title="Choose credentials JSON",
                filetypes=[("JSON", "*.json"), ("All files", "*.*")]) or cred_var.get()),
        ).grid(row=1, column=2, padx=8)
        ttk.Label(dialog, text="token path (blank = token_<name>.json):").grid(
            row=2, column=0, sticky="w", padx=8, pady=6)
        ttk.Entry(dialog, textvariable=token_var, width=44).grid(row=2, column=1, padx=8)

        def save():
            name = name_var.get().strip()
            creds = cred_var.get().strip()
            token = token_var.get().strip() or f"token_{name}.json"
            if not name or any(c in name for c in " /\\"):
                messagebox.showerror("Drive Manager", "Enter a simple account name (no spaces).")
                return
            if not creds or not os.path.exists(creds):
                messagebox.showerror("Drive Manager", "Choose an existing credentials JSON file.")
                return
            register_account(
                name, creds, token,
                accounts_path=os.path.join(ROOT, "accounts.yaml"),
            )
            dialog.destroy()
            self.refresh_accounts(select=name)
            self.log(f"Account '{name}' registered. Running audit will open the "
                     "browser once to authorize it.")
            if messagebox.askyesno(
                "Drive Manager",
                "Account added. Run the audit now to authorize it in the browser?",
            ):
                self.run_audit()

        ttk.Button(dialog, text="Add account", command=save).grid(row=3, column=1, sticky="e", padx=8, pady=10)
        ttk.Button(dialog, text="Cancel", command=dialog.destroy).grid(row=3, column=2, padx=8)

    def _on_close(self):
        self.cancel_run()
        self.root.destroy()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0
    if tk is None:
        print("Tkinter is not installed. On Linux Mint/Debian run:\n"
              "  sudo apt install python3-tk\n"
              "The CLI modules (python3 -m src.inventory etc.) work without it.")
        return 2
    os.chdir(ROOT)
    root = tk.Tk()
    DriveManagerApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
