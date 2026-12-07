from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import fake_wb  # noqa: E402
from app.csv_source import read_stocks_csv  # noqa: E402
from app.state import StateStore  # noqa: E402


class FakeWbIntegrationTest(unittest.TestCase):
    def test_full_pass_against_fake_wb(self):
        fake = fake_wb.FakeWb()
        server = ThreadingHTTPServer(("127.0.0.1", 0), fake_wb.make_handler(fake))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp_name:
                tmp = Path(tmp_name)
                env = {
                    **os.environ,
                    "WB_TOKEN": "demo-token",
                    "WB_CONTENT_API_URL": f"http://127.0.0.1:{port}",
                    "WB_MARKETPLACE_API_URL": f"http://127.0.0.1:{port}",
                    "STATE_PATH": str(tmp / "state.json"),
                    "LOG_PATH": str(tmp / "service.log"),
                    "REQUEST_MIN_INTERVAL_SECONDS": "0",
                    "LOG_FORMAT": "pretty",
                    "LOG_COLOR": "never",
                }
                result = subprocess.run(
                    [
                        sys.executable, "-m", "app", "--once", "--yes",
                        "--csv", str(ROOT / "stocks.example.csv"),
                    ],
                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("status=ok", result.stdout)
                # Two barcodes of one size are summed: 5 + 7 = 12.
                self.assertEqual(fake.stocks[1], {5001: 10, 5002: 12, 5003: 0})
                # The second warehouse is never touched.
                self.assertEqual(fake.stocks[2], {})

                doctor = subprocess.run(
                    [sys.executable, "-m", "app", "--doctor",
                     "--csv", str(ROOT / "stocks.example.csv")],
                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
                self.assertIn("всё готово", doctor.stdout)
        finally:
            server.shutdown()


class CsvEdgeCasesTest(unittest.TestCase):
    def parse(self, content: bytes):
        with tempfile.TemporaryDirectory() as tmp_name:
            path = Path(tmp_name) / "stocks.csv"
            path.write_bytes(content)
            return read_stocks_csv(path)

    def test_bom_crlf_and_leading_zero_barcode(self):
        snapshot = self.parse(
            "﻿баркод;остаток\r\n0012345;3\r\n".encode("utf-8")
        )
        self.assertEqual(snapshot.rows[0].barcode, "0012345")
        self.assertEqual(snapshot.rows[0].amount, 3)

    def test_cp1251_and_thousand_separators(self):
        snapshot = self.parse("баркод;остаток\n111;1 000\n222;2 500\n".encode("cp1251"))
        self.assertEqual([row.amount for row in snapshot.rows], [1000, 2500])

    def test_comma_delimiter_and_english_headers(self):
        snapshot = self.parse(b"barcode,amount\n111,5\n")
        self.assertEqual(snapshot.rows[0].amount, 5)

    def test_no_header_and_extra_columns(self):
        snapshot = self.parse("111;5;комментарий\n".encode("utf-8"))
        self.assertEqual(snapshot.rows[0].barcode, "111")
        self.assertEqual(snapshot.rows[0].amount, 5)

    def test_fractional_and_scientific_amounts_are_problems(self):
        snapshot = self.parse("баркод;остаток\n111;12,5\n222;1e3\n".encode("utf-8"))
        self.assertEqual(len(snapshot.rows), 0)
        self.assertEqual(len(snapshot.problems), 2)


class StateStoreTest(unittest.TestCase):
    def test_corrupt_state_is_quarantined(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            path = Path(tmp_name) / "state.json"
            path.write_text("{broken", encoding="utf-8")
            store = StateStore(path)
            self.assertEqual(store.data, {})
            quarantined = list(Path(tmp_name).glob("state.json.corrupt-*"))
            self.assertEqual(len(quarantined), 1)

    def test_history_is_capped(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            store = StateStore(Path(tmp_name) / "state.json")
            for index in range(60):
                store.set_report({"run_id": str(index), "status": "ok"})
            self.assertEqual(len(store.last_report["history"]), 50)


if __name__ == "__main__":
    unittest.main()
