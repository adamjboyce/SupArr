#!/usr/bin/env python3
"""
genre-router.py — Webhook listener for Radarr genre-based root folder routing.

Listens for Radarr webhooks and re-routes movies to the correct root folder
based on genre and overview keywords:
  - Stand-up comedy specials → /stand-up
  - Documentaries → /documentaries
  - Everything else stays in its current root folder

Runs a sweep of all existing movies on startup to catch anything already misrouted.

Environment:
  RADARR_URL       - Radarr base URL (default: http://localhost:7878)
  RADARR_API_KEY   - Radarr API key (required)
  LISTEN_PORT      - Webhook listener port (default: 7801)
"""

import json
import os
import sys
import threading
import time
import urllib.request
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
RADARR_URL = os.environ.get("RADARR_URL", "http://localhost:7878")
RADARR_API_KEY = os.environ.get("RADARR_API_KEY", "")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "7801"))

# Route rules: (target_root, check_function)
# Priority order matters — first match wins
STANDUP_KEYWORDS = [
    "stand-up", "standup", "stand up", "comedy special",
    "comedy concert", "one-man show", "one-woman show",
    "live comedy", "comedian", "comic performs",
    "netflix special", "hbo special", "prime special",
]

def log(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Radarr API
# ---------------------------------------------------------------------------
def radarr_api(path, method="GET", data=None):
    url = f"{RADARR_URL}/api/v3{path}"
    headers = {
        "X-Api-Key": RADARR_API_KEY,
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(url, headers=headers, method=method)
    if data:
        req.data = json.dumps(data).encode()
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def get_all_movies():
    return radarr_api("/movie")


def get_movie(movie_id):
    return radarr_api(f"/movie/{movie_id}")


def update_movie(movie):
    return radarr_api(f"/movie/{movie['id']}?moveFiles=true", method="PUT", data=movie)


# ---------------------------------------------------------------------------
# Genre detection
# ---------------------------------------------------------------------------
def classify_movie(movie):
    """Determine the correct root folder for a movie based on genre/overview.
    Returns the target root folder path, or None if current is correct."""
    genres = [g.lower() for g in movie.get("genres", [])]
    overview = (movie.get("overview", "") or "").lower()
    title = (movie.get("title", "") or "").lower()
    current_path = movie.get("path", "")

    # Documentary check — genre-based, simple
    if "documentary" in genres:
        if "/documentaries" not in current_path:
            return "/documentaries"
        return None

    # Stand-up check — comedy genre + keyword in overview or title
    if "comedy" in genres:
        all_text = overview + " " + title
        for keyword in STANDUP_KEYWORDS:
            if keyword in all_text:
                if "/stand-up" not in current_path:
                    return "/stand-up"
                return None

    return None


def route_movie(movie):
    """Check and re-route a single movie if needed. Returns True if moved."""
    target_root = classify_movie(movie)
    if target_root is None:
        return False

    title = movie.get("title", "?")
    year = movie.get("year", "?")
    old_path = movie.get("path", "?")

    # Build new path: /stand-up/Movie Title (Year)
    folder_name = os.path.basename(old_path)
    new_path = f"{target_root}/{folder_name}"

    log(f"  Routing: {title} ({year})")
    log(f"    From: {old_path}")
    log(f"    To:   {new_path}")

    movie["path"] = new_path
    movie["rootFolderPath"] = target_root

    try:
        update_movie(movie)
        log(f"  Moved successfully")
        return True
    except Exception as e:
        log(f"  Failed to move: {e}")
        return False


# ---------------------------------------------------------------------------
# Full sweep
# ---------------------------------------------------------------------------
def full_sweep():
    """Scan all movies and re-route any that are misplaced."""
    log("=== Full sweep starting ===")
    try:
        movies = get_all_movies()
    except Exception as e:
        log(f"  Failed to fetch movies: {e}")
        return

    log(f"  {len(movies)} movies to check")
    moved = 0
    for movie in movies:
        if route_movie(movie):
            moved += 1
            time.sleep(1)  # Don't hammer Radarr

    log(f"=== Full sweep complete: {moved} movies re-routed ===")


# ---------------------------------------------------------------------------
# Webhook handler
# ---------------------------------------------------------------------------
class WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)

        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"OK")

        try:
            payload = json.loads(body)
            event_type = payload.get("eventType", "")

            if event_type in ("Download", "MovieAdded", "MovieFileImported"):
                movie_data = payload.get("movie", {})
                movie_id = movie_data.get("id")
                title = movie_data.get("title", "?")
                log(f"Webhook: {event_type} for '{title}' (id:{movie_id})")

                if movie_id:
                    # Fetch full movie details from Radarr
                    threading.Thread(
                        target=handle_movie_event,
                        args=(movie_id,),
                        daemon=True,
                    ).start()
            elif event_type == "Test":
                log("Webhook test received — connection OK")
            else:
                pass  # Ignore other events silently
        except json.JSONDecodeError:
            log("Invalid JSON in webhook payload")
        except Exception as e:
            log(f"Error processing webhook: {e}")

    def do_GET(self):
        """Health check endpoint."""
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        stats = {"status": "ok", "service": "genre-router"}
        self.wfile.write(json.dumps(stats).encode())

    def log_message(self, format, *args):
        pass  # Suppress default HTTP logging


def handle_movie_event(movie_id):
    """Fetch movie details and route if needed."""
    time.sleep(5)  # Wait for Radarr to finish processing
    try:
        movie = get_movie(movie_id)
        route_movie(movie)
    except Exception as e:
        log(f"  Error handling movie {movie_id}: {e}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    if not RADARR_API_KEY:
        log("ERROR: RADARR_API_KEY not set")
        sys.exit(1)

    log("Genre router starting...")
    log(f"  Radarr: {RADARR_URL}")
    log(f"  Listening on port {LISTEN_PORT}")

    # Full sweep on startup
    full_sweep()

    # Start webhook listener
    server = HTTPServer(("0.0.0.0", LISTEN_PORT), WebhookHandler)
    log(f"Webhook listener ready on port {LISTEN_PORT}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Shutting down")
        server.server_close()


if __name__ == "__main__":
    main()
