from __future__ import annotations

import argparse
import sys
import time

from .config import Config
from .service import StockSyncService
from .state import JsonLogger, StateStore
from .status_server import start_status_server
from .wb_client import WbClient


def _confirm(question: str) -> bool:
    if not sys.stdin.isatty():
        print(
            "First run needs confirmation, but stdin is not a terminal. "
            "Re-run with --yes or set CONFIRM_FIRST_RUN=false.",
            file=sys.stderr,
        )
        return False
    try:
        return input(question).strip().lower() in {"y", "yes", "д", "да"}
    except EOFError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wb-stocks-sync",
        description="Sync FBS stocks from stocks.csv to Wildberries.",
    )
    parser.add_argument("--once", action="store_true", help="run one pass and exit")
    parser.add_argument("--full", action="store_true", help="send all stocks, not only changed")
    parser.add_argument("--dry-run", action="store_true", help="do not write to WB")
    parser.add_argument(
        "--yes", action="store_true", help="confirm the first run without asking"
    )
    parser.add_argument("--csv", help="path to stocks.csv (overrides STOCKS_CSV_PATH)")
    args = parser.parse_args(argv)

    config = Config.from_env()
    if args.csv:
        object.__setattr__(config, "stocks_csv_path", type(config.stocks_csv_path)(args.csv))
    if args.dry_run:
        object.__setattr__(config, "dry_run", True)
    if args.yes:
        object.__setattr__(config, "confirm_first_run", False)

    errors = config.validate()
    if errors:
        for error in errors:
            print(f"config error: {error}", file=sys.stderr)
        print("Copy .env.example to .env and fill it in.", file=sys.stderr)
        return 1

    logger = JsonLogger(config.log_path)
    state = StateStore(config.state_path)
    client = WbClient(
        token=config.token,
        content_api_url=config.content_api_url,
        marketplace_api_url=config.marketplace_api_url,
        max_retries=config.max_retries,
        min_interval_seconds=config.request_min_interval_seconds,
        logger=logger,
    )
    service = StockSyncService(
        config=config,
        client=client,
        state=state,
        logger=logger,
        confirm=None if args.yes else _confirm,
    )

    if args.once:
        report = service.run_once(force_full=args.full)
        print(
            f"status={report.status} products={report.products} "
            f"changed={report.changed} updated={report.updated} "
            f"failed={report.failed} problems={len(report.problems)}"
        )
        if report.error:
            print(report.error, file=sys.stderr)
        if report.status in {"ok", "dry_run", "skipped"}:
            return 0
        return 2 if report.status == "partial" else 1

    server = start_status_server(
        config.status_host, config.status_port, lambda: state.last_report
    )
    logger(
        "service_started",
        {
            "status_url": f"http://{config.status_host}:{config.status_port}/",
            "poll_interval_seconds": config.poll_interval_seconds,
            "csv": str(config.stocks_csv_path),
            "warehouse_name": config.warehouse_name,
            "dry_run": config.dry_run,
        },
    )
    try:
        while True:
            started = time.monotonic()
            service.run_once()
            elapsed = time.monotonic() - started
            time.sleep(max(1.0, config.poll_interval_seconds - elapsed))
    except KeyboardInterrupt:
        logger("service_stopped", {})
    finally:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
