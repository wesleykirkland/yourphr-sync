"""phr-sync: YourPHR -> Health Assistant.

python -m phr_sync               the service: a pass every PHR_SYNC_INTERVAL_SECONDS
python -m phr_sync once [--force [--status]]   one pass now (--force re-sends everything,
                                               keeping medication statuses set in Health
                                               Assistant unless --status)
python -m phr_sync import-fasten [--dry-run]   one-time move of Fasten's records into YourPHR
python -m phr_sync check                       validate the settings and the doctors file

Settings come from the environment (README.md, "Configuration").
"""

from __future__ import annotations

import argparse
import logging
import sys

from phr_sync import __version__, fasten_import, telemetry
from phr_sync.clients import Fasten, SyncError, YourPHR
from phr_sync.metrics import Metrics, serve
from phr_sync.sync import Config, locked_pass, run_forever

NOT_CONFIGURED = "not configured: %s"
log = logging.getLogger("phr_sync")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="phr-sync")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run a pass every interval (the default)")
    once = sub.add_parser("once", help="run one pass now")
    once.add_argument("--force", action="store_true", help="re-send every record")
    once.add_argument(
        "--status",
        action="store_true",
        help="with --force, also overwrite medication statuses set in Health Assistant",
    )
    fasten = sub.add_parser("import-fasten", help="move Fasten OnPrem's records into YourPHR")
    fasten.add_argument("--dry-run", action="store_true", help="count, upload nothing")
    sub.add_parser("check", help="validate the settings and the doctors file, then exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _import_fasten(dry_run: bool) -> int:
    fcfg = fasten_import.FastenConfig.from_env()
    if problems := fcfg.problems():
        log.error(NOT_CONFIGURED, "; ".join(problems))
        return 2
    client = Fasten(fcfg.fasten_url, verify=fcfg.fasten_verify_tls)
    target = YourPHR(fcfg.yourphr_url)
    try:
        n = fasten_import.run(fcfg, dry_run=dry_run, fasten=client, yourphr=target)
    except SyncError:
        log.exception("import failed")
        return 1
    finally:
        client.close()
        target.close()
    log.info("%s %d Fasten sources", "would move" if dry_run else "moved", n)
    return 0


def _check(cfg: Config) -> int:
    if problems := cfg.problems():
        for problem in problems:
            log.error(NOT_CONFIGURED, problem)
        return 2
    doctors = cfg.doctors()
    log.info(
        "configuration ok: %s -> %s; doctors file: %s",
        cfg.yourphr_url,
        cfg.ha_url,
        (
            f"{len(doctors)} doctors, {len(doctors.duplicates)} duplicate rules "
            f"({cfg.doctors_file})"
            if cfg.doctors_file
            else "none"
        ),
    )
    return 0


def _once(cfg: Config, metrics: Metrics, *, force: bool, status: bool) -> int:
    if problems := cfg.problems():
        log.error(NOT_CONFIGURED, "; ".join(problems))
        return 2
    try:
        return 0 if locked_pass(cfg, metrics, force=force, status=status) else 1
    finally:
        telemetry.shutdown()  # flush the pass's spans and metrics before exiting


def _serve(cfg: Config, metrics: Metrics) -> int:
    serve(metrics, cfg.metrics_port)
    log.info(
        "phr-sync: %s -> %s every %ds; metrics on :%d",
        cfg.yourphr_url,
        cfg.ha_url,
        cfg.interval_seconds,
        cfg.metrics_port,
    )
    run_forever(cfg, metrics)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    if args.command == "import-fasten":
        return _import_fasten(args.dry_run)
    cfg = Config.from_env()
    if args.command == "check":
        return _check(cfg)
    metrics = Metrics()
    telemetry.setup(metrics)
    if args.command == "once":
        if args.status and not args.force:
            parser.error("--status only applies with --force")
        return _once(cfg, metrics, force=args.force, status=args.status)
    return _serve(cfg, metrics)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
