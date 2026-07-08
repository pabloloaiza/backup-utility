#!/usr/bin/env python3
"""
backup_sync.py — Offline folder backup / mirror with move detection.

Features
--------
* Asks for SOURCE and DESTINATION folders (native GUI picker, with CLI fallback).
* Recursively backs up every subfolder.
* Detects files that were *moved or renamed* (by content hash) and moves them
  inside the backup instead of re-copying the data — important for big files
  on USB sticks / external hard drives.
* Mirror mode: files/folders deleted from the source are removed from the
  backup so the backup stays an exact copy.
* Writes a detailed, timestamped log of everything copied, updated, moved,
  or removed (both to screen and to a log file).
* Pure Python standard library — runs unchanged on Windows and Linux.
* Designed for offline targets (no network assumptions, resumable, safe).

Usage
-----
GUI (default — pops up two folder pickers):
    python backup_sync.py

Headless / scripted:
    python backup_sync.py --source /path/to/src --dest /path/to/backup
    python backup_sync.py --source D:\\Photos --dest E:\\Backup\\Photos --dry-run
    python backup_sync.py -s ./src -d ./backup --no-gui --no-delete

Options:
    -s, --source DIR   Source folder
    -d, --dest   DIR   Destination (backup) folder
        --dry-run      Show what would happen, change nothing
        --no-delete    Additive mode: never delete from the backup
        --no-gui       Never open dialogs; require --source/--dest
        --quiet        Only print the summary, not every file
"""

import argparse
import hashlib
import os
import shutil
import sys
from collections import defaultdict
from datetime import datetime

CHUNK = 1024 * 1024  # 1 MiB read buffer for hashing/copying
LOG_PREFIX = "backup_log_"  # the program's own logs — never mirrored/deleted


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
class Logger:
    """Writes log lines to the console and to a log file at once."""

    def __init__(self, log_path, quiet=False):
        self.quiet = quiet
        self.counts = defaultdict(int)
        self.errors = []
        self._fh = None
        try:
            self._fh = open(log_path, "a", encoding="utf-8")
        except OSError as e:
            print(f"[WARN] Could not open log file {log_path}: {e}")
        self.log_path = log_path

    def line(self, text, also_console=True):
        if self._fh:
            self._fh.write(text + "\n")
        if also_console and not self.quiet:
            print(text)

    def event(self, kind, detail):
        """kind: COPY/UPDATE/MOVE/DELETE/MKDIR/RMDIR/SKIP/ERROR"""
        self.counts[kind] += 1
        if kind == "ERROR":
            self.errors.append(detail)
        # SKIP lines are noisy; only write them to the file, not the console.
        self.line(f"{kind:<7} {detail}", also_console=(kind != "SKIP"))

    def close(self):
        if self._fh:
            self._fh.flush()
            self._fh.close()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def file_hash(path):
    """SHA-256 of a file, read in chunks (memory-safe for large files)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def scan_tree(root):
    """
    Walk a directory tree.

    Returns (files, dirs) where:
      files: {relative_path: (size, mtime)}
      dirs:  set of relative directory paths
    Relative paths always use '/' so they compare correctly across OSes.
    """
    files = {}
    dirs = set()
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir != ".":
            dirs.add(rel_dir.replace(os.sep, "/"))
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            try:
                st = os.stat(full)
                files[rel] = (st.st_size, int(st.st_mtime))
            except OSError:
                # broken symlink / permission — record size 0 so it still syncs-attempt
                files[rel] = (0, 0)
    return files, dirs


def to_os(root, rel):
    """Turn a '/'-separated relative path into a real OS path under root."""
    return os.path.join(root, *rel.split("/"))


def ensure_parent(path):
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


# --------------------------------------------------------------------------- #
# Folder selection
# --------------------------------------------------------------------------- #
def pick_folder_gui(title):
    """Native folder picker via tkinter. Returns path or None."""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    path = filedialog.askdirectory(title=title, mustexist=True)
    root.destroy()
    return path or None


def resolve_folders(args):
    """Figure out source & dest from args / GUI / prompt."""
    source, dest = args.source, args.dest

    if not args.no_gui and (source is None or dest is None):
        try:
            if source is None:
                print("Select the SOURCE folder in the dialog window...")
                source = pick_folder_gui("Select SOURCE folder (the one to back up)")
            if dest is None:
                print("Select the DESTINATION (backup) folder...")
                dest = pick_folder_gui("Select DESTINATION / backup folder")
        except Exception as e:
            print(f"[WARN] GUI picker unavailable ({e}). Falling back to text input.")

    # Text fallback
    if source is None:
        source = input("Source folder: ").strip().strip('"')
    if dest is None:
        dest = input("Destination (backup) folder: ").strip().strip('"')

    return source, dest


# --------------------------------------------------------------------------- #
# Core sync
# --------------------------------------------------------------------------- #
def sync(source, dest, log, dry_run=False, allow_delete=True):
    src_files, src_dirs = scan_tree(source)
    dst_files, dst_dirs = scan_tree(dest)

    # Never treat the program's own log files as backup content.
    for rel in [r for r in dst_files if os.path.basename(r).startswith(LOG_PREFIX)]:
        del dst_files[rel]

    src_set = set(src_files)
    dst_set = set(dst_files)

    new_paths = src_set - dst_set        # in source, not in backup
    gone_paths = dst_set - src_set       # in backup, not in source
    common = src_set & dst_set           # in both

    # ---- 1. Detect MOVES / RENAMES ------------------------------------- #
    # A move = a new source file whose content matches a backup file that is
    # otherwise about to be deleted. Group candidates by size first (cheap),
    # only hash when sizes collide.
    moved_pairs = []  # (old_rel_in_dest, new_rel) — file already on the backup drive
    if new_paths and gone_paths:
        gone_by_size = defaultdict(list)
        for rel in gone_paths:
            gone_by_size[dst_files[rel][0]].append(rel)

        # Hash caches so we never hash the same file twice.
        gone_hash = {}
        for rel in list(new_paths):
            size = src_files[rel][0]
            candidates = gone_by_size.get(size)
            if not candidates:
                continue
            try:
                new_h = file_hash(to_os(source, rel))
            except OSError as e:
                log.event("ERROR", f"hash {rel}: {e}")
                continue
            match = None
            for cand in candidates:
                if cand not in gone_hash:
                    try:
                        gone_hash[cand] = file_hash(to_os(dest, cand))
                    except OSError:
                        gone_hash[cand] = None
                if gone_hash[cand] == new_h:
                    match = cand
                    break
            if match:
                moved_pairs.append((match, rel))
                candidates.remove(match)
                new_paths.discard(rel)
                gone_paths.discard(match)

    for old_rel, new_rel in moved_pairs:
        old_os = to_os(dest, old_rel)
        new_os = to_os(dest, new_rel)
        detail = f"{old_rel}  ->  {new_rel}"
        if dry_run:
            log.event("MOVE", detail)
            continue
        try:
            ensure_parent(new_os)
            shutil.move(old_os, new_os)
            log.event("MOVE", detail)
        except OSError as e:
            log.event("ERROR", f"move {detail}: {e}")

    # ---- 2. Create directories that exist only in source --------------- #
    for rel in sorted(src_dirs - dst_dirs):
        target = to_os(dest, rel)
        if dry_run:
            log.event("MKDIR", rel)
            continue
        try:
            os.makedirs(target, exist_ok=True)
            log.event("MKDIR", rel)
        except OSError as e:
            log.event("ERROR", f"mkdir {rel}: {e}")

    # ---- 3. Copy NEW files --------------------------------------------- #
    for rel in sorted(new_paths):
        s = to_os(source, rel)
        d = to_os(dest, rel)
        size = src_files[rel][0]
        if dry_run:
            log.event("COPY", f"{rel} ({human(size)})")
            continue
        try:
            ensure_parent(d)
            shutil.copy2(s, d)
            log.event("COPY", f"{rel} ({human(size)})")
        except OSError as e:
            log.event("ERROR", f"copy {rel}: {e}")

    # ---- 4. Update CHANGED files (present in both) --------------------- #
    for rel in sorted(common):
        s_size, s_mtime = src_files[rel]
        d_size, d_mtime = dst_files[rel]
        changed = (s_size != d_size) or (abs(s_mtime - d_mtime) > 2)
        if not changed:
            log.event("SKIP", rel)
            continue
        # Size/mtime differ — confirm with a hash so we don't recopy needlessly.
        try:
            if s_size == d_size and file_hash(to_os(source, rel)) == file_hash(to_os(dest, rel)):
                log.event("SKIP", rel)
                continue
        except OSError:
            pass
        s = to_os(source, rel)
        d = to_os(dest, rel)
        if dry_run:
            log.event("UPDATE", f"{rel} ({human(s_size)})")
            continue
        try:
            ensure_parent(d)
            shutil.copy2(s, d)
            log.event("UPDATE", f"{rel} ({human(s_size)})")
        except OSError as e:
            log.event("ERROR", f"update {rel}: {e}")

    # ---- 5. Delete files removed from source (mirror mode) ------------- #
    if allow_delete:
        for rel in sorted(gone_paths):
            d = to_os(dest, rel)
            if dry_run:
                log.event("DELETE", rel)
                continue
            try:
                os.remove(d)
                log.event("DELETE", rel)
            except OSError as e:
                log.event("ERROR", f"delete {rel}: {e}")

        # Remove now-empty directories that no longer exist in source.
        for rel in sorted(dst_dirs - src_dirs, key=len, reverse=True):
            d = to_os(dest, rel)
            if dry_run:
                log.event("RMDIR", rel)
                continue
            try:
                if os.path.isdir(d) and not os.listdir(d):
                    os.rmdir(d)
                    log.event("RMDIR", rel)
            except OSError as e:
                log.event("ERROR", f"rmdir {rel}: {e}")
    else:
        for rel in sorted(gone_paths):
            log.event("SKIP", f"kept (not in source): {rel}")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main():
    p = argparse.ArgumentParser(description="Offline folder backup with move detection.")
    p.add_argument("-s", "--source")
    p.add_argument("-d", "--dest")
    p.add_argument("--dry-run", action="store_true", help="Preview only; change nothing.")
    p.add_argument("--no-delete", action="store_true", help="Additive mode: never delete from backup.")
    p.add_argument("--no-gui", action="store_true", help="Never open dialogs.")
    p.add_argument("--quiet", action="store_true", help="Print only the summary.")
    args = p.parse_args()

    source, dest = resolve_folders(args)

    # Validate
    if not source or not os.path.isdir(source):
        print(f"ERROR: source folder does not exist: {source!r}")
        sys.exit(1)
    source = os.path.abspath(source)
    if not dest:
        print("ERROR: no destination folder given.")
        sys.exit(1)
    dest = os.path.abspath(dest)
    if not os.path.isdir(dest):
        os.makedirs(dest, exist_ok=True)

    # Safety: refuse to back a folder up into itself or a subfolder of itself.
    s_norm = os.path.normcase(os.path.realpath(source))
    d_norm = os.path.normcase(os.path.realpath(dest))
    if d_norm == s_norm or d_norm.startswith(s_norm + os.sep):
        print("ERROR: destination must not be the source folder or inside it.")
        sys.exit(1)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(dest, f"backup_log_{stamp}.txt")
    log = Logger(log_path, quiet=args.quiet)

    log.line("=" * 70)
    log.line(f"Backup run  : {datetime.now().isoformat(timespec='seconds')}")
    log.line(f"Source      : {source}")
    log.line(f"Destination : {dest}")
    log.line(f"Mode        : {'DRY-RUN (no changes)' if args.dry_run else 'LIVE'}"
             f"{'' if not args.no_delete else '  |  additive (no deletes)'}")
    log.line("=" * 70)

    try:
        sync(source, dest, log,
             dry_run=args.dry_run,
             allow_delete=not args.no_delete)
    except KeyboardInterrupt:
        log.line("\n[ABORTED by user]")

    # Summary
    c = log.counts
    log.line("-" * 70)
    log.line("SUMMARY")
    log.line(f"  Copied (new) : {c['COPY']}")
    log.line(f"  Updated      : {c['UPDATE']}")
    log.line(f"  Moved/renamed: {c['MOVE']}")
    log.line(f"  Deleted      : {c['DELETE']}")
    log.line(f"  Folders made : {c['MKDIR']}")
    log.line(f"  Folders removed: {c['RMDIR']}")
    log.line(f"  Unchanged    : {c['SKIP']}")
    log.line(f"  Errors       : {c['ERROR']}")
    log.line(f"Log saved to  : {log_path}")
    log.line("=" * 70)
    log.close()

    if c["ERROR"]:
        sys.exit(2)


if __name__ == "__main__":
    main()
