#!/usr/bin/env python3
"""F1 2026 calendar prediction dashboard — local web GUI."""

import json
import sys
import threading
import webbrowser
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
SEASON_PATH = ROOT / "data" / "season_2026.json"
GUI_DIR = Path(__file__).resolve().parent
PORT = 8765

_refresh_lock = threading.Lock()


def _scripts_path():
    sys.path.insert(0, str(ROOT / "scripts"))


def load_season():
    if not SEASON_PATH.exists():
        return None
    with open(SEASON_PATH) as f:
        return json.load(f)


def ensure_schedule(season):
    if season.get("schedule"):
        return season
    _scripts_path()
    from f1_utils import enable_fastf1_cache
    from fetch_season import save_season, schedule_entries

    fastf1 = enable_fastf1_cache()
    schedule = fastf1.get_event_schedule(2026)
    season["schedule"] = schedule_entries(schedule)
    save_season(season)
    return season


def build_dashboard():
    _scripts_path()
    from predict_calendar import build_dashboard

    season = load_season()
    if not season:
        return {
            "calendar": [],
            "generated": None,
            "error": "No season data — use Update from FastF1.",
        }
    season = ensure_schedule(season)
    return build_dashboard(season)


def recompute_dashboard():
    """Fast path: rebuild predictions from cached season JSON only."""
    return build_dashboard()


def fetch_season_data(*, full=False):
    """Slow path: pull new sessions from FastF1 (incremental or full re-sync)."""
    with _refresh_lock:
        _scripts_path()
        from fetch_season import refresh_season

        try:
            refresh_season(incremental=not full, full=full)
            dash = build_dashboard()
            dash["fetch_mode"] = "full" if full else "incremental"
            return dash
        except Exception as exc:
            dash = build_dashboard()
            dash["refresh_error"] = str(exc)
            dash["fetch_mode"] = "full" if full else "incremental"
            return dash


class DashboardHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(GUI_DIR), **kwargs)

    def log_message(self, format, *args):
        pass

    def _json_response(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _parse_fetch_mode(self, qs):
        fetch = qs.get("fetch", [None])[0]
        if fetch in ("full", "all"):
            return "full"
        if fetch in ("incremental", "fastf1", "1", "true", "yes"):
            return "incremental"
        return None

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)

        if parsed.path == "/api/dashboard":
            fetch_mode = self._parse_fetch_mode(qs)
            recompute = qs.get("recompute", ["0"])[0] in ("1", "true", "yes")
            # Legacy: refresh=1 without fetch= means recompute only (fast)
            if qs.get("refresh", ["0"])[0] in ("1", "true", "yes") and not fetch_mode:
                recompute = True

            if fetch_mode == "full":
                payload = fetch_season_data(full=True)
            elif fetch_mode == "incremental":
                payload = fetch_season_data(full=False)
            elif recompute:
                payload = recompute_dashboard()
                payload["recomputed"] = True
            else:
                payload = build_dashboard()
            self._json_response(payload)
            return

        if parsed.path == "/api/race":
            try:
                round_num = int(qs.get("round", ["1"])[0])
            except ValueError:
                self._json_response({"error": "Invalid round"}, 400)
                return
            session_key = qs.get("session", [None])[0]
            fetch_mode = self._parse_fetch_mode(qs)
            recompute = qs.get("recompute", ["0"])[0] in ("1", "true", "yes")

            if fetch_mode == "full":
                dash = fetch_season_data(full=True)
            elif fetch_mode == "incremental":
                dash = fetch_season_data(full=False)
            elif recompute:
                dash = recompute_dashboard()
            else:
                dash = build_dashboard()

            _scripts_path()
            from predict_calendar import get_round_payload

            detail = get_round_payload(dash, round_num, session_key)
            if not detail:
                self._json_response({"error": "Round not found"}, 404)
                return
            detail["generated"] = dash.get("generated")
            detail["season_fetched"] = dash.get("season_fetched")
            detail["frontier_round"] = dash.get("frontier_round")
            if dash.get("refresh_error"):
                detail["refresh_error"] = dash["refresh_error"]
            self._json_response(detail)
            return

        if parsed.path == "/":
            self.path = "/index.html"
        return super().do_GET()


def main():
    server = HTTPServer(("127.0.0.1", PORT), DashboardHandler)
    url = f"http://127.0.0.1:{PORT}"
    print(f"F1 Calendar Dashboard running at {url}")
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
