"""Serve the timetable application and its built web interface on loopback."""

import argparse
from pathlib import Path
import sys
from threading import Thread
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.application import TimetableApplication
from backend.profiles import ProfileCorruptError, ProfileStore
from backend.web import create_server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000, help="Use 0 for an available local port")
    parser.add_argument("--root", type=Path, default=ROOT / "profiles")
    parser.add_argument("--assets", type=Path, default=ROOT / "frontend" / "dist")
    parser.add_argument("--no-seed", action="store_true", help="Start with an empty store instead of seeding Bahria")
    parser.add_argument("--open-browser", action="store_true", help="Open the app in the default web browser")
    args = parser.parse_args()
    if not (args.assets / "index.html").is_file():
        parser.error("Build the frontend first: npm --prefix frontend run build")
    profiles = ProfileStore(args.root)
    try:
        profiles.initialize(seed_default=not args.no_seed)
    except ProfileCorruptError as error:
        print(f"Profile recovery required: {error}", file=sys.stderr)
    with create_server(("127.0.0.1", args.port), TimetableApplication(profiles), args.assets) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Timetable application: {url}", flush=True)
        if args.open_browser:
            Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
