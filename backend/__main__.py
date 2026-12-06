"""Entry point: ``python -m backend`` (used by run.sh).

Validates configuration before importing the server so bad settings (a
non-loopback host, the reserved port 8000, a remote Ollama URL) never start it.
"""
from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from backend.config import ConfigError, load_settings


def _yes(question: str) -> bool:
    """--yes: no prompt, but still show what is being confirmed."""
    print(question)
    return True


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend", description="Run the JARVIS backend.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check-config", action="store_true",
                       help="validate settings, print 'HOST PORT' and exit")
    group.add_argument("--check-db", action="store_true",
                       help="read-only database report (integrity, version, backups, ACLs)")
    group.add_argument("--backup-db", action="store_true", help="write a consistent backup")
    group.add_argument("--restore-backup", metavar="PATH",
                       help="restore a backup (stop JARVIS first)")
    group.add_argument("--recover-restore", action="store_true",
                       help="finish or undo a restore that was interrupted (stop JARVIS first)")
    group.add_argument("--init-new-db", action="store_true",
                       help="create a new, empty database although backups of an old one exist")
    group.add_argument("--repair-incomplete", action="store_true",
                       help="remove unanswered final user messages (after a verified backup)")
    parser.add_argument("--yes", action="store_true",
                        help="confirm --restore-backup, --recover-restore, --init-new-db or "
                             "--repair-incomplete without a prompt")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
    except ConfigError as error:
        print(f"JARVIS configuration error: {error}", file=sys.stderr)
        return 2

    if args.check_config:
        print(f"{settings.host} {settings.port}")
        return 0

    if (args.check_db or args.backup_db or args.restore_backup is not None or args.recover_restore
            or args.init_new_db or args.repair_incomplete):
        from backend.storage import commands

        def confirm(word: str) -> commands.Confirm:
            return _yes if args.yes else commands.tty_confirm(word)

        if args.check_db:
            return commands.check_db(settings, sys.stdout)
        if args.backup_db:
            return commands.backup_db(settings, sys.stdout)
        if args.restore_backup is not None:
            return commands.restore_db(settings, args.restore_backup, confirm("restore"), sys.stdout)
        if args.recover_restore:
            return commands.recover_db(settings, confirm("recover"), sys.stdout)
        if args.init_new_db:
            return commands.init_new_db(settings, confirm("new database"), sys.stdout)
        return commands.repair_incomplete(settings, confirm("repair"), sys.stdout)

    import uvicorn

    from backend.main import create_app

    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=False,      # backend.middleware logs requests with request IDs
        server_header=False,
        proxy_headers=False,   # never trust X-Forwarded-* headers
    )
    # Design §10.4.4 step 6: a database that could not be closed cleanly means status 1.
    return 1 if getattr(app.state, "shutdown_failed", False) else 0


if __name__ == "__main__":
    sys.exit(main())
