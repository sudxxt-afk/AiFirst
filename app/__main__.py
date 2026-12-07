from __future__ import annotations

import argparse
import signal
import sys
import time
from pathlib import Path

from . import __version__
from .config import Config
from .csv_source import read_stocks_csv
from .service import StockSyncService
from .state import JsonLogger, StateStore
from .status_server import start_status_server
from .wb_client import WbClient, token_expiry_epoch


def _acquire_lock(state_path: Path):
    """Refuse to run two copies against one account and state file."""
    try:
        import fcntl
    except ImportError:
        return None
    lock_path = state_path.parent / "service.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    return handle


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


def _doctor(config, client, service) -> int:
    """Read-only health check: config, token, warehouse, cards, CSV."""
    ok = True

    def check(label: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and good
        mark = "✓" if good else "✗"
        print(f"{mark} {label}" + (f": {detail}" if detail else ""))

    check("конфигурация", True, f"склад «{config.warehouse_name}», файл {config.stocks_csv_path}")
    expiry = token_expiry_epoch(config.token)
    if expiry is None:
        check("токен", True, "не JWT, срок проверить нельзя")
    else:
        days = int((expiry - time.time()) // 86400)
        check("токен", days >= 0, f"истекает через {days} дн.")
    try:
        warehouse = service.warehouse()
        check(
            "склад",
            not warehouse.is_deleting,
            f"{warehouse.name} ({warehouse.id})"
            + (", на техработах" if warehouse.is_processing else ""),
        )
    except Exception as exc:
        check("склад", False, str(exc))
        warehouse = None
    mapping: dict[str, int] = {}
    try:
        mapping = client.barcode_to_chrt_map()
        check("карточки", bool(mapping), f"баркодов в карточках: {len(mapping)}")
    except Exception as exc:
        check("карточки", False, str(exc))
    snapshot = read_stocks_csv(config.stocks_csv_path)
    if snapshot.missing:
        check("файл", False, f"{config.stocks_csv_path} не найден")
    elif snapshot.empty:
        check("файл", False, "пустой")
    else:
        unknown = sum(1 for row in snapshot.rows if row.barcode not in mapping)
        check(
            "файл",
            True,
            f"строк {snapshot.total_rows}, корректных {len(snapshot.rows)}, "
            f"битых {len(snapshot.problems)}, неизвестных баркодов {unknown}",
        )
    print("Итог:", "всё готово к запуску" if ok else "есть проблемы, см. выше")
    return 0 if ok else 1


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
    parser.add_argument("--warehouse-name", help="warehouse name (overrides WB_WAREHOUSE_NAME)")
    parser.add_argument("--warehouse-id", type=int, help="warehouse id (overrides WB_WAREHOUSE_ID)")
    parser.add_argument("--content-api-url", help="content API base URL")
    parser.add_argument("--marketplace-api-url", help="marketplace API base URL")
    parser.add_argument("--status-port", type=int, help="status page port")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="check config, token, warehouse, cards and CSV without writing",
    )
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    config = Config.from_env()
    if args.csv:
        object.__setattr__(config, "stocks_csv_path", type(config.stocks_csv_path)(args.csv))
    if args.dry_run:
        object.__setattr__(config, "dry_run", True)
    if args.yes:
        object.__setattr__(config, "confirm_first_run", False)
    if args.warehouse_name:
        object.__setattr__(config, "warehouse_name", args.warehouse_name)
    if args.warehouse_id:
        object.__setattr__(config, "warehouse_id", args.warehouse_id)
    if args.content_api_url:
        object.__setattr__(config, "content_api_url", args.content_api_url.rstrip("/"))
    if args.marketplace_api_url:
        object.__setattr__(
            config, "marketplace_api_url", args.marketplace_api_url.rstrip("/")
        )
    if args.status_port:
        object.__setattr__(config, "status_port", args.status_port)

    errors = config.validate()
    if errors:
        for error in errors:
            print(f"config error: {error}", file=sys.stderr)
        print("Copy .env.example to .env and fill it in.", file=sys.stderr)
        return 1

    lock = _acquire_lock(config.state_path)
    if lock is False:
        print(
            "another copy of the service is already running with this state",
            file=sys.stderr,
        )
        return 1

    logger = JsonLogger(
        config.log_path,
        log_format=config.log_format,
        log_level=config.log_level,
        log_color=config.log_color,
    )
    state = StateStore(config.state_path)
    client = WbClient(
        token=config.token,
        content_api_url=config.content_api_url,
        marketplace_api_url=config.marketplace_api_url,
        max_retries=config.max_retries,
        min_interval_seconds=config.request_min_interval_seconds,
        logger=logger,
    )
    expiry = token_expiry_epoch(config.token)
    if expiry is not None:
        days_left = int((expiry - time.time()) // 86400)
        if days_left < 14:
            logger("token_expiring", {"days_left": days_left})

    service = StockSyncService(
        config=config,
        client=client,
        state=state,
        logger=logger,
        confirm=None if args.yes else _confirm,
    )

    if args.doctor:
        return _doctor(config, client, service)

    if args.once:
        report = service.run_once(force_full=args.full)
        print(
            f"status={report.status} products={report.products} "
            f"changed={report.changed} updated={report.updated} "
            f"failed={report.failed} problems={len(report.problems)}"
        )
        if report.error:
            print(report.error, file=sys.stderr)
        if report.status == "skipped" and "not confirmed" in report.note:
            return 1
        if report.status in {"ok", "dry_run", "skipped"}:
            return 0
        return 2 if report.status == "partial" else 1

    server = None
    try:
        server = start_status_server(
            config.status_host,
            config.status_port,
            lambda: state.last_report,
            poll_interval_seconds=config.poll_interval_seconds,
        )
    except OSError as exc:
        # A busy status port must not stop stock synchronization.
        logger("status_server_failed", {"error": str(exc), "port": config.status_port})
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
    stopping = {"flag": False}

    def _stop(signum, frame):
        stopping["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    def file_stamp():
        try:
            stat = config.stocks_csv_path.stat()
            return (stat.st_size, stat.st_mtime_ns)
        except OSError:
            return None

    try:
        while not stopping["flag"]:
            started = time.monotonic()
            service.run_once()
            stamp = file_stamp()
            deadline = time.monotonic() + max(
                1.0, config.poll_interval_seconds - (time.monotonic() - started)
            )
            # Wake early when the exchange file changes instead of waiting
            # for the next minute: check the stamp every 2 seconds and
            # give the writer a short debounce to finish.
            while not stopping["flag"] and time.monotonic() < deadline:
                time.sleep(min(2.0, deadline - time.monotonic()))
                if file_stamp() != stamp:
                    time.sleep(2.0)
                    break
    except KeyboardInterrupt:
        logger("service_stopped", {})
    finally:
        if server is not None:
            server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
