"""Command line: python -m roupadetreino <command>"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from .anchor import anchor_pending
from .backup import BackupError, create_backup, generate_keypair, restore_backup
from .config import Config, ConfigError, load_config
from .db import SchemaError, connect, init_schema
from .http import PoliteClient
from .orchestrator import collection_day, run_collection, utc_now
from .report import write_report
from .seal import seal_day, verify_seals
from .sources import build_filters, build_paces, build_scrapers

log = logging.getLogger("roupadetreino")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="roupadetreino", description=__doc__)
    parser.add_argument("--config", default="config.yaml", help="path to config.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="create the database")
    sub.add_parser("run", help="daily collection: scrape, seal, anchor, back up")
    p_verify = sub.add_parser("verify", help="check the daily seals")
    p_verify.add_argument("--date", help="only this day (YYYY-MM-DD)")
    sub.add_parser("anchor", help="retry OpenTimestamps for seals not anchored yet")
    sub.add_parser("backup", help="make an encrypted backup now")
    p_report = sub.add_parser("report", help="write the daily collection-health report")
    p_report.add_argument("--date", help="which day (YYYY-MM-DD); defaults to today")
    p_restore = sub.add_parser("restore", help="decrypt a backup into a new database file")
    p_restore.add_argument("backup_file", type=Path)
    p_restore.add_argument("--private-key", type=Path, required=True)
    p_restore.add_argument("--to", type=Path, required=True, help="new database path")
    p_keygen = sub.add_parser("keygen", help="create the backup key pair")
    p_keygen.add_argument("--private", type=Path, required=True,
                          help="where to write the PRIVATE key (move it off this machine afterwards)")
    p_keygen.add_argument("--public", type=Path, required=True)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        if args.command == "keygen":
            generate_keypair(args.private, args.public)
            print(f"Keys created. Public: {args.public}  Private: {args.private}")
            print("Move the PRIVATE key off this machine; only the public key is needed for backups.")
            return 0
        if args.command == "restore":
            restore_backup(args.backup_file, args.private_key, args.to)
            print(f"Restored to {args.to}")
            return 0

        config = load_config(args.config)
        conn = connect(config.database_path)
        try:
            init_schema(conn)
            if args.command == "init-db":
                print(f"Database ready at {config.database_path}")
                return 0
            if args.command == "run":
                return _run(config, conn)
            if args.command == "verify":
                problems = verify_seals(conn, args.date)
                for p in problems:
                    print(f"PROBLEM: {p}")
                print("All seals OK." if not problems else f"{len(problems)} problem(s) found.")
                return 0 if not problems else 1
            if args.command == "anchor":
                done, pending = anchor_pending(conn)
                print(f"Anchored {done}; still pending {pending}.")
                return 0 if pending == 0 else 1
            if args.command == "backup":
                out = create_backup(conn, config.backup.directory, config.backup.public_key_file,
                                    config.backup.keep, datetime.now(UTC), config.snapshots_dir)
                print(f"Backup written: {out}")
                return 0
            if args.command == "report":
                day = args.date or collection_day(config.timezone)
                path = write_report(conn, day, config.reports_dir)
                print(f"Report written: {path}")
                return 0
        finally:
            conn.close()
    except (ConfigError, BackupError, SchemaError, OSError, sqlite3.Error) as exc:
        log.error("%s", exc)
        return 2
    return 2  # pragma: no cover


def _run(config: Config, conn) -> int:
    """The daily job. Each step runs even if an earlier one partly failed; exit code says if anything did."""
    failures = 0
    day = collection_day(config.timezone)
    scrapers = build_scrapers(config.sources)
    if not scrapers:
        log.error("no enabled sources in config")
        return 2
    client = PoliteClient(config.http)

    result = run_collection(conn, scrapers, client, day, filters=build_filters(config.sources),
                            max_workers=config.http.parallel_sources, paces=build_paces(config.sources))
    log.info("run %d for %s finished: %s", result.run_id, day, result.status)
    if result.status != "ok":
        failures += 1

    try:
        seal = seal_day(conn, day, config.snapshots_dir, utc_now())
    except (OSError, sqlite3.Error) as exc:
        # e.g. snapshot files left from a deleted database: report it, but still anchor and back up.
        log.error("could not seal %s: %s", day, exc)
        failures += 1
    else:
        if seal is None:
            log.info("no new seal for %s (nothing collected, or same data as the existing seal)", day)
        else:
            log.info("sealed %s v%d: %d rows, sha256 %s", seal.date, seal.version, seal.row_count, seal.sha256)

    if config.anchoring.enabled:
        _, pending = anchor_pending(conn)
        if pending:
            log.warning("%d seal(s) not anchored yet; run 'anchor' later", pending)
            failures += 1

    if config.backup.enabled:
        try:
            out = create_backup(conn, config.backup.directory, config.backup.public_key_file,
                                config.backup.keep, datetime.now(UTC), config.snapshots_dir)
            log.info("backup written: %s", out)
        except (BackupError, OSError) as exc:
            log.error("backup failed: %s", exc)
            failures += 1

    try:
        report_path = write_report(conn, day, config.reports_dir)
        log.info("report written: %s", report_path)
    except (OSError, sqlite3.Error) as exc:
        log.error("could not write report: %s", exc)
        failures += 1

    return 0 if failures == 0 else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
