from __future__ import annotations

import argparse
import hashlib
import logging
from pathlib import Path
from typing import Any, Callable
import sys

from . import __version__
from .backup import BackupManager
from .config import load_configuration
from .database import DatabaseManager
from .exceptions import BackupError, ConfigurationError
from .logging_utils import initialize_logger
from .logging_utils import EventId
from .state import StateManager


_VIDEO_MEDIA_EXTENSIONS = {
    ".mp4",
    ".m4v",
    ".mov",
    ".webm",
    ".mkv",
    ".avi",
    ".mpg",
    ".mpeg",
    ".ts",
    ".bin",
}


def _find_existing_video_file(entry_dir: Path) -> Path | None:
    if not entry_dir.is_dir():
        return None

    preferred = entry_dir / "media.mp4"
    if preferred.is_file():
        return preferred

    candidates = [
        path
        for path in entry_dir.iterdir()
        if path.is_file()
        and not path.name.startswith(".")
        and path.suffix.lower() in _VIDEO_MEDIA_EXTENSIONS
    ]
    return candidates[0] if len(candidates) == 1 else None


def _calculate_md5(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as media_file:
        for chunk in iter(lambda: media_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the Kaltura backup workflow",
        epilog="Use --config to point to a specific configuration file.",
    )
    parser.add_argument(
        "--config",
        default="config.ini",
        help="Path to the configuration file (default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be processed without writing backup artifacts",
    )
    parser.add_argument(
        "--log-ks",
        action="store_true",
        help="Write the Kaltura session KS to the log file (requires --dry-run)",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Retry only entries that were previously marked as failed in the saved state",
    )
    parser.add_argument(
        "--db-sync",
        "--sync-db",
        "--database-sync",
        action="store_true",
        dest="database_sync",
        help="Sync Kaltura entries to the configured MySQL database once per day",
    )
    parser.add_argument(
        "--force-db-sync",
        "--force-sync-db",
        action="store_true",
        dest="force_database_sync",
        help="Force a database sync even when it has already run today",
    )
    parser.add_argument(
        "--backfill-missing-md5",
        action="store_true",
        help="Calculate and store missing MD5 hashes for downloaded videos",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"kaltura-backup {__version__}",
    )
    return parser


def main(
    argv: list[str] | None = None,
    client_manager_factory: Callable[[Any, Any], Any] | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.backfill_missing_md5 and (
        args.database_sync
        or args.force_database_sync
        or args.retry_failed
        or args.dry_run
        or args.log_ks
    ):
        print(
            "--backfill-missing-md5 cannot be combined with backup or database-sync options.",
            file=sys.stderr,
        )
        return 2

    if args.log_ks and not args.dry_run:
        print("The --log-ks option can only be used together with --dry-run.", file=sys.stderr)
        return 2

    try:
        configuration = load_configuration(Path(args.config))
        logger = initialize_logger(configuration)
        if args.database_sync:
            logger.set_level(logging.DEBUG)
        print(f"Starting Kaltura backup using configuration: {args.config}")

        if args.backfill_missing_md5:
            if configuration.database is None:
                print(
                    "MD5 backfill requested but no [mysql] section is configured.",
                    file=sys.stderr,
                )
                return 2

            try:
                database_manager = DatabaseManager(configuration, logger)
                database_manager.ensure_schema()
                entry_ids = database_manager.get_entries_missing_md5_hash()
                updated = 0
                skipped = 0
                for entry_id in entry_ids:
                    media_path = _find_existing_video_file(
                        configuration.paths.backup_dir / entry_id
                    )
                    if media_path is None:
                        skipped += 1
                        logger.warning(
                            EventId.WARNING,
                            f"Could not identify a downloaded video file for {entry_id}; MD5 hash was not updated.",
                        )
                        continue

                    try:
                        md5_hash = _calculate_md5(media_path)
                    except OSError as exc:
                        skipped += 1
                        logger.error(
                            EventId.ERROR,
                            f"Could not calculate MD5 hash for {entry_id} from {media_path}: {exc}",
                        )
                        continue

                    database_manager.update_entry_md5_hash(entry_id, md5_hash)
                    updated += 1

                message = (
                    f"MD5 backfill completed: {updated} updated, {skipped} skipped "
                    f"out of {len(entry_ids)} entries missing hashes."
                )
                logger.info(EventId.APPLICATION_STOP, message)
                print(message)
                return 0
            except Exception as exc:
                logger.exception(EventId.ERROR, "MD5 backfill failed", exc)
                print(f"MD5 backfill error: {exc}", file=sys.stderr)
                return 1

        state_manager = StateManager(configuration)
        state_manager.load()

        if client_manager_factory is not None:
            client_manager = client_manager_factory(configuration, logger)
        else:
            client_manager = None
            try:
                from .client import KalturaClientManager

                client_manager = KalturaClientManager(configuration, logger)
            except ImportError:  # pragma: no cover - fallback for missing SDK
                client_manager = type(
                    "ClientManagerStub",
                    (),
                    {
                        "connect": lambda self: None,
                        "disconnect": lambda self: None,
                        "list_entries": lambda self, *args, **kwargs: [],
                        "get_entry": lambda self, entry_id: {"id": entry_id, "name": entry_id},
                    },
                )()

        if args.log_ks and hasattr(client_manager, "set_log_ks_enabled"):
            client_manager.set_log_ks_enabled(True)

        if args.database_sync:
            if configuration.database is None:
                print("Database sync requested but no [mysql] section is configured.", file=sys.stderr)
                return 2
            try:
                logger.info(EventId.APPLICATION_START, "Database-only sync requested.")
                database_manager = DatabaseManager(configuration, logger)
                if hasattr(client_manager, "set_xml_response_handler"):
                    client_manager.set_xml_response_handler(database_manager.store_xml_response)
                logger.info(EventId.CONNECTING, "Connecting Kaltura client for database sync.")
                client_manager.connect()
                synced = database_manager.sync_if_due(client_manager, force=args.force_database_sync)
                message = "Database sync completed." if synced else "Database sync skipped; it was already completed today or returned no entries."
                logger.info(EventId.APPLICATION_STOP, message)
                print(message)
                return 0
            except Exception as exc:  # pragma: no cover - surfaced in CLI output
                logger.exception(EventId.ERROR, "Database-only sync failed", exc)
                print(f"Database sync error: {exc}", file=sys.stderr)
                return 1
            finally:
                client_manager.disconnect()

        database_entry_ids: list[str] | None = None
        database_entry_updated_at: dict[str, int | None] | None = None
        database_manager = None
        if configuration.database is not None:
            try:
                logger.info(EventId.APPLICATION_START, "Running daily database sync before backup workflow.")
                logger.info(EventId.CONNECTING, "Connecting Kaltura client for database sync.")
                client_manager.connect()
                database_manager = DatabaseManager(configuration, logger)
                if hasattr(client_manager, "set_xml_response_handler"):
                    client_manager.set_xml_response_handler(database_manager.store_xml_response)
                database_manager.sync_if_due(client_manager, force=args.force_database_sync)
                database_entry_updated_at = database_manager.get_backup_entry_updated_at()
                database_entry_ids = list(database_entry_updated_at)
            except Exception as exc:
                logger.exception(EventId.ERROR, "Database sync before backup failed", exc)
                print(f"Database sync skipped because of an error: {exc}", file=sys.stderr)
                database_entry_ids = []
                database_entry_updated_at = {}
                database_manager = None
                client_manager.disconnect()

        manager = BackupManager(
            configuration=configuration,
            state_manager=state_manager,
            client_manager=client_manager,
            logger=logger,
            dry_run=args.dry_run,
            database_entry_ids=database_entry_ids,
            database_entry_updated_at=database_entry_updated_at,
            database_manager=database_manager,
        )

        if args.retry_failed:
            failed_entries = state_manager.failed_entries()
            if not failed_entries:
                print("No failed entries found in state to retry.")
                return 0
            manager.run(failed_entries)
        else:
            manager.run()
        return 0
    except ConfigurationError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except BackupError as exc:
        print(f"Backup error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
