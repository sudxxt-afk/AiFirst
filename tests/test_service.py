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

    def resolve_warehouse(self, name, warehouse_id):
        return Warehouse(id=warehouse_id or 686143, name=name)

    def barcode_to_chrt_map(self):
        self.mapping_calls += 1
        return dict(self.mapping)

    def update_stocks(self, warehouse_id, stocks):
        if self.fail_chrt & set(stocks):
            raise WbApiError(400, "bad chrtId")
        self.sent.append(dict(stocks))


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

    def test_unknown_barcode_refreshes_mapping_once(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            csv_path = write_csv(tmp, "баркод;остаток\n111;10\n999;7\n")
            client = FakeClient({"111": 1})
            service = make_service(tmp, make_config(tmp, csv_path), client)

            report = service.run_once()
            self.assertEqual(report.status, "ok")
            self.assertEqual(client.mapping_calls, 2)
            self.assertEqual(len(report.problems), 1)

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
