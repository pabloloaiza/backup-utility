# Offline Backup / Sync

A single-file Python program that mirrors a source folder to a backup folder
(external drive, USB stick, etc.). It backs up every subfolder, detects files
that were **moved or renamed** so it doesn't waste time re-copying them, removes
files that were deleted from the source, and writes a full log of what it did.

Pure Python standard library — no installs, runs the same on **Windows and Linux**.

## Requirements

Python 3.6 or newer. That's it. (The optional GUI folder picker uses `tkinter`,
which ships with the standard Python installers on Windows and macOS, and is the
`python3-tk` package on most Linux distros. If it isn't available, the program
falls back to asking for the paths in the terminal.)

## Running it

Just double-click `backup_sync.py` or run it with no arguments — two folder
picker windows appear, one for the source and one for the destination:

```
python backup_sync.py
```

To skip the dialogs (for scripts, scheduled jobs, or headless machines), pass the
folders directly:

```
# Windows
python backup_sync.py --source "D:\Photos" --dest "E:\Backup\Photos"

# Linux
python3 backup_sync.py --source /home/me/Photos --dest /media/usb/Backup/Photos
```

### Options

| Option | What it does |
|--------|--------------|
| `-s`, `--source DIR` | Source folder to back up |
| `-d`, `--dest DIR`   | Destination / backup folder (created if missing) |
| `--dry-run`          | Preview every action without changing anything |
| `--no-delete`        | Additive mode — never delete from the backup |
| `--no-gui`           | Never open dialogs; requires `--source`/`--dest` |
| `--quiet`            | Print only the final summary, not every file |

Always safe to try first:

```
python backup_sync.py -s ./mydata -d ./backup --dry-run
```

## What it does on each run

1. **Detects moves/renames first.** If a file is new in the source but its exact
   content (SHA-256 hash) matches a file that's about to be deleted from the
   backup, it is *moved* inside the backup instead of copied and re-deleted. This
   is what makes it fast for large media files on USB/external drives.
2. **Creates** any new subfolders.
3. **Copies** brand-new files.
4. **Updates** files whose contents changed (verified by hash, not just date).
5. **Deletes** files and empty folders that were removed from the source, so the
   backup stays an exact mirror. *(Disabled with `--no-delete`.)*

Files that are unchanged are skipped — nothing is copied needlessly.

## The log

Every run writes a timestamped log such as `backup_log_20260630_205624.txt` into
the destination folder, and prints the same activity to the screen. Each line is
tagged `COPY`, `UPDATE`, `MOVE`, `DELETE`, `MKDIR`, `RMDIR`, or `ERROR`, followed
by a summary count. The program's own log files are never mirrored or deleted.

## Notes for offline drives

* No network is used or assumed — point it at any mounted drive.
* Timestamps and metadata are preserved (`shutil.copy2`).
* It refuses to run if the destination is the source folder or inside it, to
  avoid an infinite copy loop.
* Interrupting with Ctrl-C is safe; just run it again to finish.
* If a run reports errors (e.g. a locked file), it exits with a non-zero code so
  scheduled jobs can detect the failure.
