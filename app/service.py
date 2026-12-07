from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from .config import Config
from .csv_source import CsvChangedDuringRead, aggregate_by_chrt, read_stocks_csv
from .state import JsonLogger, StateStore, now_iso
from .wb_client import Warehouse, WbApiError, WbClient

MAX_REPORT_ITEMS = 100


@dataclass
class RunReport:
    started_at: str = field(default_factory=now_iso)
    finished_at: str = ""
    duration_seconds: float = 0.0
    status: str = "running"  # ok | partial | error | skipped | dry_run
    warehouse: str = ""
    warehouse_id: int | None = None
    file_missing: bool = False
    file_empty: bool = False
    total_rows: int = 0
    valid_rows: int = 0
    products: int = 0
    changed: int = 0
    updated: int = 0
    failed: int = 0
    batches: int = 0
    problems: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    error: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_seconds": round(self.duration_seconds, 2),
            "status": self.status,
            "warehouse": self.warehouse,
            "warehouse_id": self.warehouse_id,
            "file_missing": self.file_missing,
            "file_empty": self.file_empty,
            "total_rows": self.total_rows,
            "valid_rows": self.valid_rows,
            "products": self.products,
            "changed": self.changed,
            "updated": self.updated,
            "failed": self.failed,
            "batches": self.batches,
            "problems": self.problems[:MAX_REPORT_ITEMS],
            "failures": self.failures[:MAX_REPORT_ITEMS],
            "error": self.error,
            "note": self.note,
        }


class StockSyncService:
    def __init__(
        self,
        config: Config,
        client: WbClient,
        state: StateStore,
        logger: JsonLogger,
        confirm: Callable[[str], bool] | None = None,
    ):
        self.config = config
        self.client = client
        self.state = state
        self.logger = logger
        self.confirm = confirm
        self._warehouse: Warehouse | None = None
        self._last_file_hash = ""
        self._last_full_sync_epoch = 0.0

    def warehouse(self) -> Warehouse:
        if self._warehouse is None:
            self._warehouse = self.client.resolve_warehouse(
                self.config.warehouse_name, self.config.warehouse_id
            )
        return self._warehouse

    def _mapping(self, context: str, force_refresh: bool = False) -> dict[str, int]:
        if not force_refresh:
            cached = self.state.cached_mapping(
                context, self.config.mapping_cache_ttl_seconds
            )
            if cached:
                return cached
        mapping = self.client.barcode_to_chrt_map()
        self.state.set_mapping(context, mapping)
        return mapping

    def _send_batch(
        self, warehouse_id: int, batch: dict[int, int], report: RunReport
    ) -> dict[int, int]:
        """Send one batch. On a data error, split it to find the bad items.

        Returns the stocks that were accepted by WB.
        """
        if not batch:
            return {}
        report.batches += 1
        try:
            if not self.config.dry_run:
                self.client.update_stocks(warehouse_id, batch)
            return dict(batch)
        except WbApiError as exc:
            if exc.auth_error or exc.retryable or len(batch) == 1:
                for chrt_id, amount in batch.items():
                    report.failures.append(
                        {
                            "chrtId": chrt_id,
                            "amount": amount,
                            "status": exc.status,
                            "error": exc.message,
                            "request_id": exc.request_id,
                        }
                    )
                return {}
            items = list(batch.items())
            middle = len(items) // 2
            accepted: dict[int, int] = {}
            accepted.update(
                self._send_batch(warehouse_id, dict(items[:middle]), report)
            )
            accepted.update(
                self._send_batch(warehouse_id, dict(items[middle:]), report)
            )
            return accepted

    def run_once(self, force_full: bool = False) -> RunReport:
        report = RunReport()
        started = time.monotonic()
        try:
            self._run(report, force_full=force_full)
        except CsvChangedDuringRead as exc:
            report.status = "skipped"
            report.note = f"{exc}; will retry on the next pass"
        except WbApiError as exc:
            report.status = "error"
            report.error = f"WB API error {exc.status}: {exc.message}"
        except Exception as exc:  # keep the loop alive, surface on status page
            report.status = "error"
            report.error = f"{type(exc).__name__}: {exc}"
        report.finished_at = now_iso()
        report.duration_seconds = time.monotonic() - started
        report.failed = len(report.failures)
        if report.status == "running":
            report.status = "partial" if report.failures else "ok"
            if self.config.dry_run:
                report.status = "dry_run"
        self.state.set_report(report.to_dict())
        self.state.save()
        self.logger(
            "run_finished",
            {
                "status": report.status,
                "products": report.products,
                "changed": report.changed,
                "updated": report.updated,
                "failed": report.failed,
                "problems": len(report.problems),
                "error": report.error,
                "note": report.note,
            },
        )
        return report

    def _run(self, report: RunReport, force_full: bool) -> None:
        snapshot = read_stocks_csv(self.config.stocks_csv_path)
        report.file_missing = snapshot.missing
        report.file_empty = snapshot.empty
        report.total_rows = snapshot.total_rows
        report.valid_rows = len(snapshot.rows)
        report.problems = [p.to_dict() for p in snapshot.problems]

        warehouse = self.warehouse()
        report.warehouse = warehouse.name
        report.warehouse_id = warehouse.id
        context = self.state.context_key(
            self.config.marketplace_api_url, warehouse.id
        )

        if snapshot.missing or snapshot.empty:
            self._handle_missing_file(report, warehouse, context)
            return

        mapping = self._mapping(context)
        totals, unknown = aggregate_by_chrt(snapshot.rows, mapping)
        if unknown:
            # A new product may have appeared in WB since the mapping was cached.
            mapping = self._mapping(context, force_refresh=True)
            totals, unknown = aggregate_by_chrt(snapshot.rows, mapping)
        report.problems.extend(p.to_dict() for p in unknown)
        report.products = len(totals)

        last_sent = self.state.last_sent(context)
        full_sync_due = (
            force_full
            or not last_sent
            or (
                self.config.full_sync_interval_seconds > 0
                and time.time() - self._last_full_sync_epoch
                >= self.config.full_sync_interval_seconds
                and self._last_full_sync_epoch > 0
            )
        )
        if snapshot.content_hash == self._last_file_hash and not full_sync_due:
            report.status = "skipped"
            report.note = "stocks.csv unchanged since the last pass"
            return

        if full_sync_due:
            to_send = dict(totals)
        else:
            to_send = {
                chrt: amount
                for chrt, amount in totals.items()
                if last_sent.get(chrt) != amount
            }
        report.changed = len(to_send)

        if (
            self.config.confirm_first_run
            and not last_sent
            and not self.config.dry_run
            and self.confirm is not None
        ):
            question = (
                f"First run: update {len(to_send)} products on warehouse "
                f"{warehouse.name!r} ({warehouse.id}) from "
                f"{self.config.stocks_csv_path}? [y/N] "
            )
            if not self.confirm(question):
                report.status = "skipped"
                report.note = "first run was not confirmed"
                return

        accepted: dict[int, int] = {}
        items = list(to_send.items())
        for start in range(0, len(items), self.config.batch_size):
            batch = dict(items[start : start + self.config.batch_size])
            accepted.update(self._send_batch(warehouse.id, batch, report))
        report.updated = 0 if self.config.dry_run else len(accepted)
        if self.config.dry_run:
            report.note = "dry run: nothing was sent to WB"

        if not self.config.dry_run:
            merged = dict(last_sent)
            merged.update(accepted)
            # Products that disappeared from the file keep their WB stock.
            self.state.set_last_sent(context, merged)
            if full_sync_due and not report.failures:
                self._last_full_sync_epoch = time.time()
        self._last_file_hash = snapshot.content_hash

    def _handle_missing_file(
        self, report: RunReport, warehouse: Warehouse, context: str
    ) -> None:
        if not self.config.zero_on_missing_file:
            report.status = "error"
            report.error = (
                "stocks.csv is missing or empty; stocks were NOT changed "
                "(set ZERO_ON_MISSING_FILE=true to zero them instead)"
            )
            return
        last_sent = self.state.last_sent(context)
        if not last_sent:
            report.status = "error"
            report.error = "stocks.csv is missing or empty and no known products to zero"
            return
        zeros = {chrt: 0 for chrt in last_sent}
        report.products = len(zeros)
        report.changed = len(zeros)
        accepted: dict[int, int] = {}
        items = list(zeros.items())
        for start in range(0, len(items), self.config.batch_size):
            batch = dict(items[start : start + self.config.batch_size])
            accepted.update(self._send_batch(warehouse.id, batch, report))
        report.updated = 0 if self.config.dry_run else len(accepted)
        report.note = "stocks.csv missing or empty; all known stocks zeroed"
        if not self.config.dry_run:
            merged = dict(last_sent)
            merged.update(accepted)
            self.state.set_last_sent(context, merged)
