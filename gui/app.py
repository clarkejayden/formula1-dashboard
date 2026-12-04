#!/usr/bin/env python3
"""F1 2026 calendar prediction dashboard — local web GUI.

Built to load fast:
  * the season predictions are computed once and kept in memory until the
    season file changes (or "Refresh predictions" is pressed), instead of on
    every request;
  * the page is served with the calendar and the default round inlined, so the
    first view paints from a single request;
  * the calendar list is sent without the per-session payloads the page never
    reads (`/api/dashboard?full=1` still returns everything);
  * responses are minified, gzip-compressed and carry ETags;
  * the server is threaded, so a browser's spare connections can't stall it.
"""

import argparse
import gzip
import hashlib
import json
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
GUI_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
INDEX_PATH = GUI_DIR / "index.html"
SEASON_PATH = DATA_DIR / "season_2026.json"
PORT = 8765
BOOT_MARKER = "<!--BOOT_DATA-->"

# Strategy & Sectors insights exist per event. Each entry: the event name as it
# appears on the calendar, the insights file, and the inputs it is built from.
INSIGHTS = {
    "Monaco Grand Prix": {
        "path": DATA_DIR / "monaco_insights.json",
        "inputs": [
            DATA_DIR / "monaco_strategy_raw.json",
            DATA_DIR / "analysis_raw.json",
            DATA_DIR / "monaco_predictions.json",
        ],
        "builder": "build_insights",
        "hint": "python3 scripts/fetch_monaco_strategy.py",
    },
}

sys.path.insert(0, str(ROOT / "scripts"))

_refresh_lock = threading.Lock()   # FastF1 downloads
_build_lock = threading.Lock()     # dashboard / insights builds
_state = {"dashboard": None, "key": None, "memo": {}}


def _mtime(path):
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _dumps(payload):
    return json.dumps(payload, separators=(",", ":"))


def _entry(body, content_type="application/json"):
    raw = body.encode()
    return {
        "raw": raw,
        "gzip": gzip.compress(raw, 6),
        "etag": '"' + hashlib.sha1(raw).hexdigest()[:16] + '"',
        "type": content_type,
    }


# ---------------------------------------------------------------------------
# Season dashboard (cached)
# ---------------------------------------------------------------------------

def load_season():
    if not SEASON_PATH.exists():
        return None
    with open(SEASON_PATH) as f:
        return json.load(f)


def ensure_schedule(season):
    if season.get("schedule"):
        return season
    from f1_utils import enable_fastf1_cache
    from fetch_season import save_season, schedule_entries

    fastf1 = enable_fastf1_cache()
    schedule = fastf1.get_event_schedule(2026)
    season["schedule"] = schedule_entries(schedule)
    save_season(season)
    return season


def _compute_dashboard():
    from predict_calendar import build_dashboard

    season = load_season()
    if not season:
        return {
            "calendar": [],
            "generated": None,
            "error": "No season data — use Update from FastF1.",
        }
    season = ensure_schedule(season)
    dash = build_dashboard(season)
    for entry in dash.get("calendar", []):
        entry["has_insights"] = insights_available(entry.get("name"))
    return dash


def get_dashboard(force=False):
    """The full dashboard, rebuilt only when the season file changes or on demand."""
    with _build_lock:
        key = _mtime(SEASON_PATH)
        if force or _state["dashboard"] is None or _state["key"] != key:
            dash = _compute_dashboard()
            _state.update(dashboard=dash, key=_mtime(SEASON_PATH), memo={})
        return _state["dashboard"]


def fetch_season_data(*, full=False):
    """Slow path: pull new sessions from FastF1 (incremental or full re-sync)."""
    with _refresh_lock:
        from fetch_season import refresh_season

        flags = {"fetch_mode": "full" if full else "incremental"}
        try:
            refresh_season(incremental=not full, full=full)
        except Exception as exc:
            flags["refresh_error"] = str(exc)
        return get_dashboard(force=True), flags


def lite_dashboard(dash, flags=None):
    """The dashboard without per-session payloads: all the calendar list needs."""
    lite = {k: v for k, v in dash.items() if k != "calendar"}
    lite["calendar"] = [{k: v for k, v in c.items() if k != "sessions"} for c in dash.get("calendar", [])]
    lite.update(flags or {})
    return lite


def round_detail(dash, round_num, session_key=None, flags=None):
    from predict_calendar import get_round_payload

    detail = get_round_payload(dash, round_num, session_key)
    if not detail:
        return None
    detail = dict(detail)
    detail["generated"] = dash.get("generated")
    detail["season_fetched"] = dash.get("season_fetched")
    detail["frontier_round"] = dash.get("frontier_round")
    detail.update(flags or {})
    return detail


def _memo(name, build):
    """Serialise + compress once per dashboard build."""
    memo = _state["memo"]
    hit = memo.get(name)
    if hit is None:
        hit = memo[name] = _entry(_dumps(build()))
    return hit


# ---------------------------------------------------------------------------
# Strategy & Sectors insights
# ---------------------------------------------------------------------------

def insights_available(event_name):
    cfg = INSIGHTS.get(event_name)
    return bool(cfg) and (cfg["path"].exists() or all(p.exists() for p in cfg["inputs"]))


def insights_entry(event_name):
    """(entry, None) with the insights JSON, or (None, error message)."""
    cfg = INSIGHTS.get(event_name)
    if not cfg:
        return None, "Strategy & Sectors data is not available for this event."
    with _build_lock:
        have_inputs = all(p.exists() for p in cfg["inputs"])
        if not have_inputs and not cfg["path"].exists():
            return None, f"Tyre and weather data not fetched yet. Run: {cfg['hint']}"
        if have_inputs and _mtime(cfg["path"]) < max(_mtime(p) for p in cfg["inputs"]):
            __import__(cfg["builder"]).main()
        key = ("insights", event_name, _mtime(cfg["path"]))
        hit = _state["memo"].get(key)
        if hit is None:
            hit = _state["memo"][key] = _entry(_dumps(json.loads(cfg["path"].read_text())))
        return hit, None


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def page_entry():
    dash = get_dashboard()
    key = ("page", _mtime(INDEX_PATH))
    hit = _state["memo"].get(key)
    if hit is None:
        boot = {"dashboard": lite_dashboard(dash)}
        if dash.get("calendar"):
            boot["detail"] = round_detail(dash, dash.get("default_round"), dash.get("default_session"))
        # "</" must not appear inside an inline <script>
        tag = ('<script id="boot-data" type="application/json">'
               + _dumps(boot).replace("</", "<\\/") + "</script>")
        html = INDEX_PATH.read_text().replace(BOOT_MARKER, tag)
        hit = _state["memo"][key] = _entry(html, "text/html; charset=utf-8")
    return hit


def _truthy(qs, name):
    return qs.get(name, ["0"])[0] in ("1", "true", "yes")


def _fetch_mode(qs):
    fetch = qs.get("fetch", [None])[0]
    if fetch in ("full", "all"):
        return "full"
    if fetch in ("incremental", "fastf1", "1", "true", "yes"):
        return "incremental"
    return None


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive: no new connection per request

    def log_message(self, format, *args):
        pass

    def _send(self, entry, status=200):
        if status == 200 and self.headers.get("If-None-Match") == entry["etag"]:
            self.send_response(304)
            self.send_header("ETag", entry["etag"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        use_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "")
        body = entry["gzip"] if use_gzip else entry["raw"]
        self.send_response(status)
        self.send_header("Content-Type", entry["type"])
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", entry["etag"])
        self.send_header("Cache-Control", "no-cache")  # reuse, but revalidate
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Access-Control-Allow-Origin", "*")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, payload, status=200):
        self._send(_entry(_dumps(payload)), status)

    def _dashboard_for(self, qs):
        """Resolve the fetch / recompute query flags to (dashboard, flags)."""
        mode = _fetch_mode(qs)
        if mode:
            return fetch_season_data(full=(mode == "full"))
        # Legacy: refresh=1 without fetch= means recompute only
        if _truthy(qs, "recompute") or _truthy(qs, "refresh"):
            return get_dashboard(force=True), {"recomputed": True}
        return get_dashboard(), {}

    def _route(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            return self._send(page_entry())

        if path == "/api/dashboard":
            dash, flags = self._dashboard_for(qs)
            if _truthy(qs, "full"):
                return self._json({**dash, **flags})
            if flags:
                return self._json(lite_dashboard(dash, flags))
            return self._send(_memo("lite", lambda: lite_dashboard(dash)))

        if path == "/api/race":
            try:
                round_num = int(qs.get("round", ["1"])[0])
            except ValueError:
                return self._json({"error": "Invalid round"}, 400)
            session_key = qs.get("session", [None])[0]
            dash, flags = self._dashboard_for(qs)
            flags.pop("recomputed", None)
            if flags:
                detail = round_detail(dash, round_num, session_key, flags)
                return self._json(detail or {"error": "Round not found"}, 200 if detail else 404)
            entry = _memo(("race", round_num, session_key),
                          lambda: round_detail(dash, round_num, session_key))
            if entry["raw"] == b"null":
                return self._json({"error": "Round not found"}, 404)
            return self._send(entry)

        if path == "/api/insights":
            try:
                round_num = int(qs.get("round", ["0"])[0])
            except ValueError:
                return self._json({"error": "Invalid round"}, 400)
            cal = get_dashboard().get("calendar", [])
            event = next((c for c in cal if c["round"] == round_num), None)
            if not event:
                return self._json({"error": "Round not found"}, 404)
            entry, error = insights_entry(event["name"])
            if error:
                return self._json({"error": error}, 404)
            return self._send(entry)

        return self._json({"error": "Not found"}, 404)

    def do_GET(self):
        try:
            self._route()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # keep the server alive; report the failure
            try:
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)
            except Exception:
                pass

    do_HEAD = do_GET


def warm_cache():
    """Build the dashboard and the page before the first request arrives."""
    dash = get_dashboard()
    page_entry()
    for c in dash.get("calendar", []):
        if c.get("has_insights"):
            insights_entry(c["name"])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    args = parser.parse_args()

    server = ThreadingHTTPServer(("127.0.0.1", args.port), DashboardHandler)
    server.daemon_threads = True
    try:
        warm_cache()
    except Exception as exc:
        print(f"Warm-up failed ({type(exc).__name__}: {exc}); will retry on first request.")
    url = f"http://127.0.0.1:{args.port}"
    print(f"F1 Calendar Dashboard running at {url}")
    print("Press Ctrl+C to stop.")
    if not args.no_browser:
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
