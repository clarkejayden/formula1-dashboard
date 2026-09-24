#!/usr/bin/env python3
"""F1 prediction dashboard — local web GUI."""

import json
import sys
import webbrowser
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
MONACO_PREDICTIONS_PATH = ROOT / "data" / "monaco_predictions.json"
SPRINT_PREDICTIONS_PATH = ROOT / "data" / "zandvoort_sprint_predictions.json"
SEASON_PATH = ROOT / "data" / "season_2026.json"
GUI_DIR = Path(__file__).resolve().parent
PORT = 8765


def ensure_monaco_predictions():
    sys.path.insert(0, str(ROOT / "scripts"))
    history_path = ROOT / "data" / "monaco_history.json"
    if not history_path.exists():
        from fetch_monaco_history import main as fetch_hist
        fetch_hist()
    if not MONACO_PREDICTIONS_PATH.exists():
        from predict_monaco import main as predict_main
        predict_main()


def ensure_sprint_predictions():
    sys.path.insert(0, str(ROOT / "scripts"))
    if not SPRINT_PREDICTIONS_PATH.exists() or not SEASON_PATH.exists():
        if not SEASON_PATH.exists():
            from fetch_season import main as fetch_season
            fetch_season()
        from predict_zandvoort_sprint import main as predict_sprint
        predict_sprint()


class DashboardHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(GUI_DIR), **kwargs)

    def log_message(self, format, *args):
        pass  # quiet server logs

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/predictions":
            ensure_monaco_predictions()
            data = MONACO_PREDICTIONS_PATH.read_text()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data.encode())
            return
        if parsed.path == "/api/sprint-predictions":
            ensure_sprint_predictions()
            data = SPRINT_PREDICTIONS_PATH.read_text()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data.encode())
            return
        if parsed.path == "/":
            self.path = "/index.html"
        return super().do_GET()


def main():
    ensure_sprint_predictions()
    server = HTTPServer(("127.0.0.1", PORT), DashboardHandler)
    url = f"http://127.0.0.1:{PORT}"
    print(f"F1 Prediction Dashboard running at {url}")
    print("Press Ctrl+C to stop.")
    try:
        webbrowser.open(url)
    except Exception:
        print(f"Open manually: {url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
        server.server_close()


if __name__ == "__main__":
    main()
