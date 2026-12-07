from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Config
from app.csv_source import aggregate_by_chrt, read_stocks_csv
from app.service import StockSyncService
from app.state import JsonLogger, StateStore
from app.wb_client import Warehouse, WbApiError


class FakeClient:
    def __init__(self, mapping=None, fail_chrt=None):
        self.mapping = mapping or {}
        self.fail_chrt = fail_chrt or set()
        self.sent: list[dict[int, int]] = []
        self.mapping_calls = 0
        self.current: dict[int, int] = {}
        self.stats = {"requests": 0, "retries": 0, "rate_limited": 0}

    def resolve_warehouse(self, name, warehouse_id):
        return Warehouse(id=warehouse_id or 686143, name=name)

    def barcode_to_chrt_map(self):
        self.mapping_calls += 1
        return dict(self.mapping)

    def update_stocks(self, warehouse_id, stocks):
        self.stats["requests"] += 1
        if self.fail_chrt & set(stocks):
            raise WbApiError(400, "bad chrtId")
        self.sent.append(dict(stocks))
        self.current.update(stocks)

    def get_stocks(self, warehouse_id, chrt_ids):
        self.stats["requests"] += 1
        return {c: self.current[c] for c in chrt_ids if c in self.current}


def make_config(tmp: Path, csv_path: Path, **overrides) -> Config:
    values = dict(
        token="test-token",
        content_api_url="https://content.example",
        marketplace_api_url="https://marketplace.example",
        common_api_url="https://common.example",
        warehouse_name="Основной склад",
        warehouse_id=None,
        stocks_csv_path=csv_path,
        poll_interval_seconds=60,
        status_host="127.0.0.1",
        status_port=8080,
        state_path=tmp / "state.json",
        log_path=None,
        batch_size=1000,
        max_retries=2,
        request_min_interval_seconds=0,
        dry_run=False,
        zero_on_missing_file=False,
        confirm_first_run=False,
        mapping_cache_ttl_seconds=3600,
        full_sync_interval_seconds=3600,
    )
    values.update(overrides)
    return Config(**values)


def write_csv(tmp: Path, text: str) -> Path:
    path = tmp / "stocks.csv"
    path.write_text(text, encoding="utf-8")
    return path


def make_service(tmp: Path, config: Config, client: FakeClient) -> StockSyncService:
    return StockSyncService(
        config=config,
        client=client,  # type: ignore[arg-type]
        state=StateStore(config.state_path),
        logger=JsonLogger(None),
    )


class CsvParsingTest(unittest.TestCase):
    def test_invalid_rows_are_reported_not_guessed(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            path = write_csv(
                tmp,
                "баркод;остаток\n111;10\n222;-3\n333;12,5\n444;\n555;н/д\n666;0\n",
            )
            snapshot = read_stocks_csv(path)
            self.assertEqual([r.barcode for r in snapshot.rows], ["111", "666"])
            self.assertEqual(len(snapshot.problems), 4)

    def test_amounts_are_summed_per_chrt(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            path = write_csv(tmp, "баркод;остаток\n111;87\n222;5\n111;3\n999;7\n")
            snapshot = read_stocks_csv(path)
            totals, unknown = aggregate_by_chrt(
                snapshot.rows, {"111": 1001, "222": 1001}
            )
            self.assertEqual(totals, {1001: 95})
            self.assertEqual([p.barcode for p in unknown], ["999"])


class ServiceTest(unittest.TestCase):
    def test_first_pass_sends_all_second_pass_only_changed(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = write_csv(tmp, "баркод;остаток\n111;10\n222;20\n")
            client = FakeClient({"111": 1, "222": 2})
            service = make_service(tmp, make_config(tmp, csv_path), client)

            report = service.run_once()
            self.assertEqual(report.status, "ok")
            self.assertEqual(client.sent, [{1: 10, 2: 20}])

            write_csv(tmp, "баркод;остаток\n111;10\n222;25\n")
            report = service.run_once()
            self.assertEqual(report.status, "ok")
            self.assertEqual(client.sent[-1], {2: 25})

    def test_missing_file_does_not_zero_stocks_by_default(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = write_csv(tmp, "баркод;остаток\n111;10\n")
            client = FakeClient({"111": 1})
            service = make_service(tmp, make_config(tmp, csv_path), client)
            self.assertEqual(service.run_once().status, "ok")

            csv_path.unlink()
            report = service.run_once()
            self.assertEqual(report.status, "error")
            self.assertEqual(len(client.sent), 1)

    def test_bad_item_is_isolated_by_splitting_batch(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = write_csv(tmp, "баркод;остаток\n111;10\n222;20\n333;30\n")
            client = FakeClient({"111": 1, "222": 2, "333": 3}, fail_chrt={2})
            service = make_service(tmp, make_config(tmp, csv_path), client)

            report = service.run_once()
            self.assertEqual(report.status, "partial")
            self.assertEqual(report.updated, 2)
            self.assertEqual(report.failed, 1)
            self.assertEqual(report.failures[0]["chrtId"], 2)

    def test_unknown_barcode_refreshes_cached_mapping_once(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = write_csv(tmp, "баркод;остаток\n111;10\n999;7\n")
            client = FakeClient({"111": 1, "999": 9})
            config = make_config(tmp, csv_path)
            service = make_service(tmp, config, client)
            # Simulate a stale cached mapping without the new barcode.
            context = service.state.context_key(
                config.marketplace_api_url,
                686143,
                content_api_url=config.content_api_url,
                token=config.token,
            )
            service.state.set_mapping(context, {"111": 1})

            report = service.run_once()
            self.assertEqual(report.status, "ok")
            self.assertEqual(client.mapping_calls, 1)
            self.assertEqual(report.products, 2)

            # A permanently unknown barcode must not force a cards
            # download on every pass.
            write_csv(tmp, "баркод;остаток\n111;10\n888;7\n")
            service.run_once()
            calls_after_first_unknown = client.mapping_calls
            write_csv(tmp, "баркод;остаток\n111;11\n888;7\n")
            service.run_once()
            self.assertEqual(client.mapping_calls, calls_after_first_unknown)

            # Same after a restart: bookkeeping is persisted in state.
            restarted = make_service(tmp, config, client)
            write_csv(tmp, "баркод;остаток\n111;12\n888;7\n")
            restarted.run_once()
            self.assertEqual(client.mapping_calls, calls_after_first_unknown)

    def test_failed_items_are_retried_on_next_pass_with_same_file(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = write_csv(tmp, "баркод;остаток\n111;10\n222;20\n")
            client = FakeClient({"111": 1, "222": 2}, fail_chrt={2})
            service = make_service(tmp, make_config(tmp, csv_path), client)

            self.assertEqual(service.run_once().status, "partial")
            client.fail_chrt = set()
            report = service.run_once()
            self.assertEqual(report.status, "ok")
            self.assertEqual(client.sent[-1], {2: 20})

    def test_truncated_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            rows = "".join(f"{1000 + i};10\n" for i in range(10))
            csv_path = write_csv(tmp, "баркод;остаток\n" + rows)
            mapping = {str(1000 + i): i for i in range(10)}
            client = FakeClient(mapping)
            service = make_service(tmp, make_config(tmp, csv_path), client)
            self.assertEqual(service.run_once().status, "ok")

            write_csv(tmp, "баркод;остаток\n1000;10\n")
            report = service.run_once()
            self.assertEqual(report.status, "error")
            self.assertIn("truncated", report.error)

    def test_mostly_unknown_barcodes_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = write_csv(
                tmp, "баркод;остаток\n111;10\n" + "".join(f"90{i};1\n" for i in range(10))
            )
            client = FakeClient({"111": 1})
            service = make_service(tmp, make_config(tmp, csv_path), client)
            report = service.run_once()
            self.assertEqual(report.status, "error")
            self.assertEqual(client.sent, [])

    def test_verification_mismatch_becomes_failure(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = write_csv(tmp, "баркод;остаток\n111;10\n222;20\n")
            client = FakeClient({"111": 1, "222": 2})
            original_get = client.get_stocks

            def lying_get(warehouse_id, chrt_ids):
                result = original_get(warehouse_id, chrt_ids)
                if 2 in result:
                    result[2] = 999
                return result

            client.get_stocks = lying_get
            service = make_service(tmp, make_config(tmp, csv_path), client)
            report = service.run_once()
            self.assertEqual(report.status, "partial")
            self.assertEqual(report.verified, 1)
            self.assertEqual(report.updated, 1)
            self.assertIn("verification mismatch", report.failures[0]["error"])

    def test_decreases_are_sent_before_increases(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = write_csv(tmp, "баркод;остаток\n111;10\n222;20\n")
            client = FakeClient({"111": 1, "222": 2})
            config = make_config(tmp, csv_path, batch_size=1)
            service = make_service(tmp, config, client)
            self.assertEqual(service.run_once().status, "ok")
            client.sent.clear()

            write_csv(tmp, "баркод;остаток\n111;50\n222;0\n")
            self.assertEqual(service.run_once().status, "ok")
            self.assertEqual(client.sent, [{2: 0}, {1: 50}])

    def test_stock_buffer_is_subtracted(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = write_csv(tmp, "баркод;остаток\n111;10\n222;1\n")
            client = FakeClient({"111": 1, "222": 2})
            config = make_config(tmp, csv_path, stock_buffer=2)
            service = make_service(tmp, config, client)
            self.assertEqual(service.run_once().status, "ok")
            self.assertEqual(client.sent, [{1: 8, 2: 0}])

    def test_zero_on_missing_file_zeroes_all_card_products(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = tmp / "stocks.csv"
            client = FakeClient({"111": 1, "222": 2})
            config = make_config(tmp, csv_path, zero_on_missing_file=True)
            service = make_service(tmp, config, client)
            report = service.run_once()
            self.assertEqual(report.status, "ok")
            self.assertEqual(client.sent, [{1: 0, 2: 0}])

    def test_first_run_confirmation_can_stop_the_pass(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = write_csv(tmp, "баркод;остаток\n111;10\n")
            client = FakeClient({"111": 1})
            config = make_config(tmp, csv_path, confirm_first_run=True)
            service = StockSyncService(
                config=config,
                client=client,  # type: ignore[arg-type]
                state=StateStore(config.state_path),
                logger=JsonLogger(None),
                confirm=lambda question: False,
            )
            report = service.run_once()
            self.assertEqual(report.status, "skipped")
            self.assertEqual(client.sent, [])


if __name__ == "__main__":
    unittest.main()
