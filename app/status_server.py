from __future__ import annotations

import html
import json
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable


def _render(report: dict) -> str:
    def esc(value) -> str:
        return html.escape(str(value if value is not None else ""))

    problems = report.get("problems", [])
    failures = report.get("failures", [])
    problem_rows = "".join(
        "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
            esc(p.get("line")), esc(p.get("barcode")),
            esc(p.get("raw_amount")), esc(p.get("reason")),
        )
        for p in problems
    ) or '<tr><td colspan="4">нет</td></tr>'
    failure_rows = "".join(
        "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
            esc(f.get("chrtId")), esc(f.get("amount")),
            esc(f.get("status")), esc(f.get("error")),
        )
        for f in failures
    ) or '<tr><td colspan="4">нет</td></tr>'

    history = report.get("history", [])[-10:][::-1]
    history_rows = "".join(
        "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
            esc(h.get("finished_at")), esc(h.get("status")),
            esc(h.get("updated")), esc(h.get("failed")),
            esc(h.get("duration_seconds")),
        )
        for h in history
    ) or '<tr><td colspan="5">нет</td></tr>'

    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="30">
<title>Остатки WB — статус</title>
<style>
body{{font-family:system-ui,sans-serif;margin:2rem;max-width:900px}}
table{{border-collapse:collapse;width:100%;margin:1rem 0}}
td,th{{border:1px solid #ccc;padding:.35rem .6rem;text-align:left}}
.ok{{color:#137333}}.partial{{color:#b06000}}.error{{color:#a50e0e}}
</style></head><body>
<h1>Синхронизация остатков WB</h1>
<p>Статус: <b class="{esc(report.get('status'))}">{esc(report.get('status') or 'ещё не запускался')}</b></p>
<p>Склад: {esc(report.get('warehouse'))} ({esc(report.get('warehouse_id'))})</p>
<p>Последний проход: {esc(report.get('started_at'))} — {esc(report.get('finished_at'))}
({esc(report.get('duration_seconds'))} c)</p>
<p>Проверено чтением обратно: {esc(report.get('verified'))}, запросов к API за проход:
{esc(report.get('api_requests'))}, повторов: {esc(report.get('api_retries'))}</p>
<p>Строк в файле: {esc(report.get('total_rows'))}, корректных: {esc(report.get('valid_rows'))},
товаров: {esc(report.get('products'))}, изменилось: {esc(report.get('changed'))},
обновлено: {esc(report.get('updated'))}, не прошло: {esc(report.get('failed'))}</p>
<p>{esc(report.get('error'))}</p><p>{esc(report.get('note'))}</p>
<h2>Проблемные строки файла</h2>
<table><tr><th>Строка</th><th>Баркод</th><th>Остаток</th><th>Причина</th></tr>{problem_rows}</table>
<h2>Последние проходы</h2>
<table><tr><th>Время</th><th>Статус</th><th>Обновлено</th><th>Упало</th><th>Секунд</th></tr>{history_rows}</table>
<h2>Не обновилось в WB</h2>
<table><tr><th>chrtId</th><th>Остаток</th><th>HTTP</th><th>Ошибка</th></tr>{failure_rows}</table>
</body></html>"""


def report_age_seconds(report: dict) -> float | None:
    finished = report.get("finished_at")
    if not finished:
        return None
    try:
        moment = datetime.fromisoformat(finished)
    except ValueError:
        return None
    return max(0.0, time.time() - moment.timestamp())


def start_status_server(
    host: str,
    port: int,
    report_provider: Callable[[], dict],
    poll_interval_seconds: int = 60,
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            report = report_provider()
            if self.path in {"/status.json", "/health"}:
                age = report_age_seconds(report)
                stale_after = max(180, poll_interval_seconds * 3)
                fresh = age is not None and age <= stale_after
                body = json.dumps(
                    {
                        "ok": fresh
                        and report.get("status") in {"ok", "dry_run", "skipped", "partial"},
                        "stale": not fresh,
                        "age_seconds": round(age, 1) if age is not None else None,
                        "report": report,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                content_type = "application/json; charset=utf-8"
            elif self.path == "/":
                body = _render(report).encode("utf-8")
                content_type = "text/html; charset=utf-8"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args) -> None:
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server
