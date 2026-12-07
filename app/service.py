from __future__ import annotations

import json
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Callable

from .config import Config
from .csv_source import CsvChangedDuringRead, aggregate_by_chrt, read_stocks_csv
from .state import JsonLogger, StateStore, now_iso
from .wb_client import Warehouse, WbApiError, WbClient, token_expiry_epoch

MAX_REPORT_ITEMS = 100


@dataclass
class RunReport:
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    started_at: str = field(default_factory=now_iso)
    finished_at: str = ""
    duration_seconds: float = 0.0
    status: str = "running"  # ok | partial | error | skipped | dry_run
    warehouse: str = ""
    warehouse_id: int | None = None
    file_missing: bool = False
    file_empty: bool = False
    file_hash: str = ""
    file_size: int = 0
    total_rows: int = 0
    valid_rows: int = 0
    products: int = 0
    changed: int = 0
    updated: int = 0
    failed: int = 0
    batches: int = 0
    verified: int = 0
    api_requests: int = 0
    api_retries: int = 0
    token_expires_in_days: int | None = None
    change_examples: list[dict] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    error: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_seconds": round(self.duration_seconds, 2),
            "status": self.status,
            "warehouse": self.warehouse,
            "warehouse_id": self.warehouse_id,
            "file_missing": self.file_missing,
            "file_empty": self.file_empty,
            "file_hash": self.file_hash,
            "file_size": self.file_size,
            "total_rows": self.total_rows,
            "valid_rows": self.valid_rows,
            "products": self.products,
            "changed": self.changed,
            "updated": self.updated,
            "failed": self.failed,
            "batches": self.batches,
            "verified": self.verified,
            "api_requests": self.api_requests,
            "api_retries": self.api_retries,
            "token_expires_in_days": self.token_expires_in_days,
            "change_examples": self.change_examples[:20],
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
        # Unknown-barcode refresh bookkeeping lives in persisted state,
        # so restarts do not re-download all cards either.

    def warehouse(self) -> Warehouse:
        if self._warehouse is None:
            self._warehouse = self.client.resolve_warehouse(
                self.config.warehouse_name, self.config.warehouse_id
            )
        return self._warehouse

    def _mapping(
        self, context: str, force_refresh: bool = False
    ) -> tuple[dict[str, int], bool]:
        """Return (mapping, fetched_fresh)."""
        if not force_refresh:
            cached = self.state.cached_mapping(
                context, self.config.mapping_cache_ttl_seconds
            )
            if cached:
                return cached, False
        mapping = self.client.barcode_to_chrt_map()
        self.state.set_mapping(context, mapping)
        return mapping, True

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
            if exc.auth_error:
                report.error = f"WB API auth error {exc.status}: {exc.message}"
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

    def _verify(
        self, warehouse_id: int, accepted: dict[int, int], report: RunReport
    ) -> dict[int, int]:
        """Read stocks back and compare.

        PUT returns 204 even when a field name is misspelled and nothing
        was updated, so the read-back is the only proof of delivery.
        Mismatches become failures and are retried on the next pass.
        """
        if not accepted or self.config.dry_run or not self.config.verify_after_update:
            return accepted
        try:
            actual = self.client.get_stocks(warehouse_id, list(accepted.keys()))
        except WbApiError as exc:
            report.note = (
                f"verification read failed ({exc.status}: {exc.message}); "
                "stocks were sent but not confirmed"
            )
            return accepted
        confirmed: dict[int, int] = {}
        for chrt_id, amount in accepted.items():
            if actual.get(chrt_id) == amount:
                confirmed[chrt_id] = amount
            else:
                report.failures.append(
                    {
                        "chrtId": chrt_id,
                        "amount": amount,
                        "status": None,
                        "error": (
                            f"verification mismatch: expected {amount}, "
                            f"WB has {actual.get(chrt_id)}"
                        ),
                        "request_id": "",
                    }
                )
        report.verified = len(confirmed)
        return confirmed

    def run_once(self, force_full: bool = False) -> RunReport:
        report = RunReport()
        previous_status = self.state.last_report.get("status", "")
        started = time.monotonic()
        stats_before = dict(getattr(self.client, "stats", {}))
        expiry = token_expiry_epoch(self.config.token)
        if expiry is not None:
            report.token_expires_in_days = int((expiry - time.time()) // 86400)
        self.logger(
            "run_started",
            {"csv": str(self.config.stocks_csv_path), "dry_run": self.config.dry_run},
            level="DEBUG",
        )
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
        stats_after = getattr(self.client, "stats", {})
        report.api_requests = stats_after.get("requests", 0) - stats_before.get(
            "requests", 0
        )
        report.api_retries = stats_after.get("retries", 0) - stats_before.get(
            "retries", 0
        )
        report.failed = len(report.failures)
        if report.status == "running":
            if report.failures:
                report.status = "partial" if report.updated else "error"
            else:
                report.status = "ok"
            if self.config.dry_run and not report.failures:
                report.status = "dry_run"
        self.state.set_report(report.to_dict())
        self.state.save()
        self.logger(
            "run_finished",
            {
                "run_id": report.run_id,
                "status": report.status,
                "file_hash": report.file_hash,
                "warehouse": report.warehouse,
                "warehouse_id": report.warehouse_id,
                "duration_seconds": round(report.duration_seconds, 2),
                "total_rows": report.total_rows,
                "products": report.products,
                "changed": report.changed,
                "updated": report.updated,
                "failed": report.failed,
                "batches": report.batches,
                "verified": report.verified,
                "api_requests": report.api_requests,
                "api_retries": report.api_retries,
                "problems": len(report.problems),
                "problem_examples": report.problems[:5],
                "failure_examples": report.failures[:5],
                "error": report.error,
                "note": report.note,
            },
        )
        self._alert_if_needed(report, previous_status)
        return report

    def _alert_if_needed(self, report: RunReport, previous_status: str) -> None:
        """POST a JSON alert on status change, never on every pass.

        Works with any webhook receiver (Telegram bridge, ntfy, a small
        relay). The payload contains the run summary only, no token.
        """
        url = self.config.alert_webhook_url
        if not url:
            return
        bad = report.status in {"error", "partial"}
        recovered = previous_status in {"error", "partial"} and report.status == "ok"
        if not bad and not recovered:
            return
        if bad and previous_status == report.status:
            return  # already alerted, do not spam every minute
        payload = json.dumps(
            {
                "event": "recovered" if recovered else "stock_sync_problem",
                "run_id": report.run_id,
                "status": report.status,
                "warehouse": report.warehouse,
                "updated": report.updated,
                "failed": report.failed,
                "problems": len(report.problems),
                "error": report.error,
                "finished_at": report.finished_at,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            request = urllib.request.Request(
                url,
                data=payload,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(request, timeout=10).read()
        except Exception as exc:  # alerting must never break sync
            self.logger("alert_failed", {"error": str(exc)}, level="WARNING")

    def _run(self, report: RunReport, force_full: bool) -> None:
        snapshot = read_stocks_csv(self.config.stocks_csv_path)
        report.file_hash = snapshot.content_hash[:16]
        try:
            report.file_size = self.config.stocks_csv_path.stat().st_size
        except OSError:
            report.file_size = 0
        report.file_missing = snapshot.missing
        report.file_empty = snapshot.empty
        report.total_rows = snapshot.total_rows
        report.valid_rows = len(snapshot.rows)
        report.problems = [p.to_dict() for p in snapshot.problems]

        warehouse = self.warehouse()
        report.warehouse = warehouse.name
        report.warehouse_id = warehouse.id
        if warehouse.is_processing:
            report.note = "warehouse is processing; WB may answer 406"
        context = self.state.context_key(
            self.config.marketplace_api_url,
            warehouse.id,
            content_api_url=self.config.content_api_url,
            token=self.config.token,
        )

        if snapshot.missing or snapshot.empty:
            self._handle_missing_file(report, warehouse, context)
            return

        mapping, fetched_fresh = self._mapping(context)
        totals, unknown = aggregate_by_chrt(snapshot.rows, mapping)
        if unknown and not fetched_fresh:
            # A new product may have appeared in WB since the mapping was
            # cached. Refresh at most once per cache TTL for the same set of
            # unknown barcodes, otherwise permanently unknown barcodes in
            # the file would force a full cards download every minute.
            unknown_barcodes = sorted({p.barcode for p in unknown})
            saved = self.state.data.get("unknown_refresh") or {}
            refresh_due = (
                saved.get("context") != context
                or saved.get("barcodes") != unknown_barcodes
                or time.time() - float(saved.get("epoch", 0))
                >= max(60, self.config.mapping_cache_ttl_seconds)
            )
            if refresh_due:
                self.state.data["unknown_refresh"] = {
                    "context": context,
                    "barcodes": unknown_barcodes,
                    "epoch": time.time(),
                }
                mapping, _ = self._mapping(context, force_refresh=True)
                totals, unknown = aggregate_by_chrt(snapshot.rows, mapping)
        report.problems.extend(p.to_dict() for p in unknown)
        if self.config.stock_buffer:
            totals = {
                chrt: max(0, amount - self.config.stock_buffer)
                for chrt, amount in totals.items()
            }
        report.products = len(totals)

        if (
            self.config.max_unknown_ratio > 0
            and snapshot.rows
            and len(unknown) / len(snapshot.rows) > self.config.max_unknown_ratio
        ):
            report.status = "error"
            report.error = (
                f"{len(unknown)} of {len(snapshot.rows)} barcodes are not in WB "
                "cards; refusing to sync, the file or token may belong to "
                "another seller (MAX_UNKNOWN_RATIO=0 disables this guard)"
            )
            return

        last_sent = self.state.last_sent(context)
        last_full = self.state.last_full_sync_epoch
        if last_sent and last_full == 0:
            # State from before full-sync tracking existed: start the
            # periodic timer now instead of forcing a full resend.
            last_full = time.time()
            self.state.data["last_full_sync_epoch"] = last_full
        full_sync_due = (
            force_full
            or not last_sent
            or (
                self.config.full_sync_interval_seconds > 0
                and time.time() - last_full
                >= self.config.full_sync_interval_seconds
            )
        )

        if (
            self.config.min_known_products_ratio > 0
            and last_sent
            and len(totals) < len(last_sent) * self.config.min_known_products_ratio
        ):
            report.status = "error"
            report.error = (
                f"file has {len(totals)} products, previously known "
                f"{len(last_sent)}; refusing to sync a possibly truncated "
                "export (MIN_KNOWN_PRODUCTS_RATIO=0 disables this guard)"
            )
            return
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
        # Decreases first: an oversold item costs penalties, an item that
        # appears on sale a minute later costs almost nothing.
        to_send = dict(
            sorted(
                to_send.items(),
                key=lambda item: item[1] - last_sent.get(item[0], item[1]),
            )
        )
        report.changed = len(to_send)
        report.change_examples = [
            {"chrtId": chrt, "from": last_sent.get(chrt), "to": amount}
            for chrt, amount in list(to_send.items())[:20]
        ]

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
            if report.error.startswith("WB API auth error"):
                break
        accepted = self._verify(warehouse.id, accepted, report)
        report.updated = 0 if self.config.dry_run else len(accepted)
        if self.config.dry_run:
            report.note = "dry run: nothing was sent to WB"

        if not self.config.dry_run:
            merged = dict(last_sent)
            merged.update(accepted)
            # Products that disappeared from the file keep their WB stock.
            self.state.set_last_sent(
                context,
                merged,
                full_sync=full_sync_due and not report.failures,
            )
        # Only remember the file as done when everything went through:
        # failed items must be retried on the next pass even if the
        # file itself does not change.
        if not report.failures:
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
        mapping, _ = self._mapping(context)
        zeros = {chrt: 0 for chrt in set(mapping.values()) | set(last_sent)}
        if not zeros:
            report.status = "error"
            report.error = "stocks.csv is missing or empty and no known products to zero"
            return
        if (
            self.config.confirm_first_run
            and not self.config.dry_run
            and self.confirm is not None
            and not self.confirm(
                f"stocks.csv is missing or empty. Zero {len(zeros)} products "
                f"on warehouse {warehouse.name!r}? [y/N] "
            )
        ):
            report.status = "skipped"
            report.note = "zeroing was not confirmed"
            return
        report.products = len(zeros)
        report.changed = len(zeros)
        accepted: dict[int, int] = {}
        items = list(zeros.items())
        for start in range(0, len(items), self.config.batch_size):
            batch = dict(items[start : start + self.config.batch_size])
            accepted.update(self._send_batch(warehouse.id, batch, report))
            if report.error.startswith("WB API auth error"):
                break
        accepted = self._verify(warehouse.id, accepted, report)
        report.updated = 0 if self.config.dry_run else len(accepted)
        report.note = "stocks.csv missing or empty; all known stocks zeroed"
        if not self.config.dry_run:
            merged = dict(last_sent)
            merged.update(accepted)
            self.state.set_last_sent(context, merged)
