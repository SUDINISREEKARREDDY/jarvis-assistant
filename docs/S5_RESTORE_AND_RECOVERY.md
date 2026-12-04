# Backup, restore and recovery

Run every command from the repository folder as `.venv/bin/python -m backend <flag>`. The flags can't be combined with each other.

## Commands

| Command | What it does | JARVIS must be stopped | Typed confirmation |
|---|---|---|---|
| `--check-db` | Report only. Creates, locks, writes and chmods nothing. | no | – |
| `--backup-db` | Writes one verified backup to `data/backups/`. Never migrates. | yes | – |
| `--restore-backup PATH` | Replaces the database with a backup. The current files are moved aside, not deleted. | yes | `restore` |
| `--recover-restore` | Finishes or undoes a restore that was interrupted. | yes | `recover` |
| `--init-new-db` | Creates a new, empty database although backups of an old one exist. | yes | `new database` |
| `--repair-incomplete` | Removes only unanswered final user messages, after a verified backup. Never migrates. | yes | `repair` |

`--yes` replaces the typed confirmation. Without `--yes` and without a terminal, the command refuses.

### Exit codes

| Command | 0 | 1 | 2 | 3 | 4 / 5 |
|---|---|---|---|---|---|
| `--check-db` | ok | a problem was reported | – | – | ACL present / ACL unknown |
| `--backup-db`, `--repair-incomplete`, `--init-new-db` | done | refused or failed | – | – | – |
| `--restore-backup` | restored | refused or failed; the originals are in place | rollback or its cleanup is incomplete: use `--recover-restore` | restored, but the post-restore check or the cleanup reported something | – |
| `--recover-restore` | done, or nothing to do | refused or failed safely; run it again | needs manual attention | – | – |

Exit code 2 is also used for invalid settings and invalid flags.

## How a restore works

1. Take the instance lock. Refuse if an interrupted restore exists.
2. Copy the backup into `data/.jarvis-restore-<32hex>.tmp` and verify the copy in memory. A backup with a `-wal`, `-shm` or `-journal` file next to it is refused.
3. Show the backup's path, modification time, size and version, and ask for confirmation.
4. Hold SIGINT, SIGTERM and SIGHUP until the outcome has been printed.
5. Write the **marker**, `data/.restore-in-progress.json`, and fsync it and the folder.
6. Create `data/backups/pre-restore-<time>-<hex>/` and move `jarvis.db`, `-wal`, `-shm` and `-journal` into it as one set. Each move is link, fsync, unlink; nothing is ever renamed or overwritten.
7. Check that no `-wal`, `-shm` or `-journal` is left in `data/`, then link the restored file to `jarvis.db` and fsync the folder. **This is the commit point.**
8. Remove the temp name, run the post-restore check, then remove the marker **last**.

**Before the commit point**, any exception (including Ctrl-C) puts the original files back. **After it**, the restore is never undone: a problem is reported with exit code 3. The path of the pre-restore folder is printed whenever the folder was created.

## The marker

The marker is a JSON file with mode 0600 and at most 4096 bytes. It records identities (device and inode numbers), not progress:

- the data folder;
- the pre-restore folder's name, chosen before the folder is created;
- the restore temp file;
- each database file that will be moved.

| When | Marker |
|---|---|
| Before anything is moved | created |
| Restore finished, whatever the post-restore check says | removed |
| Every original file put back | removed |
| Rollback incomplete, or the temp name could not be removed | **kept**, together with the temp file |
| Crash, `kill -9` or power loss | still there |

While it exists, JARVIS refuses to start, and every other command that changes data refuses too. `--check-db` reports it.

If macOS gives the volume a different device number after a reboot, recovery still works: the data folder's inode shows that it is the same folder.

## What `--recover-restore` does

It decides only from what is on disk, by identity.

| What it finds | What it does |
|---|---|
| `jarvis.db` is the restored file, and the originals are in the pre-restore folder | Finishes: removes the temp name, runs the check, removes the marker |
| An original has a name in both places (a crash between link and unlink) | Removes the name in the pre-restore folder |
| Originals are in the pre-restore folder and their names in `data/` are free | Moves them back, file by file |
| Nothing was moved yet | Removes the temp file and the marker |
| Anything else | Changes nothing, exits with 2 and prints where every recorded file is |

"Anything else" means a file that the restore didn't record, an original that is in neither place, or a name that is already taken. Recovery never deletes a file whose identity isn't in the marker. It can itself be interrupted and repeated.

An empty pre-restore folder can be left behind after a rollback. It's harmless.

### Damaged marker

A marker that is damaged, or isn't a plain file you own, is refused and nothing is changed. The marker is complete on disk before the first file moves, so a marker that is empty or cut off normally means that nothing was moved. To settle it by hand:

1. Run `--check-db` and look at `data/` and the newest `data/backups/pre-restore-*` folder.
2. If that folder doesn't exist or is empty, and `data/jarvis.db` is there: move `.restore-in-progress.json` and any `.jarvis-restore-*.tmp` file out of `data/`, then start JARVIS.
3. If the folder contains `jarvis.db`, your original files are there. Don't start JARVIS. Copy the whole `data/` folder somewhere safe first, then move the original files back as a set.

## A missing database

If `jarvis.db` is missing, JARVIS creates a new one only when this looks like a first run. It refuses when any of these exist: a backup, a pre-restore folder, a restore marker, or a leftover `-wal`, `-shm` or `-journal`. Then either:

- restore with `--restore-backup PATH`; or
- start empty on purpose with `--init-new-db`, which leaves every backup and pre-restore folder unchanged.

`--init-new-db` also refuses while a leftover `-wal`, `-shm` or `-journal` exists. SQLite would delete or overwrite it next to a new database, and it may hold changes that were never written to the old one. Move it out of `data/` first.

## Maintenance commands don't migrate

`--backup-db` and `--repair-incomplete` need an existing database, data folder and backups folder, and create none of them. `--backup-db` also works when migrations are pending, because it only copies. `--repair-incomplete` refuses until JARVIS has been started once and has migrated the database.

## Retention

- The newest `JARVIS_BACKUP_KEEP` backups are kept (default 5), and this always includes the one just made. If the clock moved backwards, a warning is logged, and later backups are still sorted by the timestamps in their names.
- Manual, repair and pre-migration backups share that limit.
- A migration doesn't run if the backup made for it is gone.
- **Pre-restore folders are never pruned.** Each one is a full copy of the database. Delete them yourself once you no longer need them.
- Leftover `.jarvis-restore-*.tmp` files (a crash before the marker was written) are reported by `--check-db` but never deleted automatically. Each is also a full copy.

## Technical notes

- **Backups are in rollback-journal mode.** Header bytes 18–19 are changed from 2 (WAL) to 1 in every backup and in every in-memory copy that is verified, because a backup is a single file. The live database is never changed this way, and startup puts a restored database back into WAL mode.
- **Memory.** While a copy is being checked, both the read buffer and SQLite's own copy exist, about 2 × the database size. The peak during a backup is unchanged, about 3.05 × the database size.
- **Power loss.** JARVIS uses `fsync`. On macOS that doesn't force the drive to empty its own write cache (`F_FULLFSYNC` would), so a commit point is "durable unless the power fails at that moment".
- **`--check-db` while JARVIS is running** may read the file in the middle of a checkpoint. It then says that the results may be unreliable.

## Privacy

Deleting a conversation removes it from the live database only. It still exists in every backup, every pre-restore folder, any leftover restore temp file, and in Time Machine if `data/` is included there. To remove it everywhere, delete those copies as well.
