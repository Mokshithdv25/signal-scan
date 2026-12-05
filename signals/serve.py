#!/usr/bin/env python3
"""Serve the signal report on this computer so the mock portfolio can be edited from the page.

    signals/serve.sh            # then use http://localhost:8799/report.html
    signals/serve.sh --phone    # also reachable from a phone on the same Wi-Fi

It reads the scan's saved prices and writes one file: portfolio.csv. It downloads nothing,
has no broker connection and places no orders. Without --phone it listens on this computer
only. With --phone it also answers other devices on the local network, and only those.
"""
from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import socket
import subprocess
import threading
import webbrowser
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pandas as pd

import portfolio
from scan import CACHE, OUT, _clean, load_index_history, trim_partial_session

LOCK = threading.Lock()
PHONE = False  # set by --phone


def lan_ip() -> str | None:
    """This computer's address on the local network (no packet is sent to find it)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        ip = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()
    return ip if ipaddress.ip_address(ip).is_private else None


def local_name() -> str | None:
    """The name other devices on the network can use, like my-macbook.local."""
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        name = ""
    return f"{name}.local" if name else None


def our_hosts(port: int) -> set[str]:
    names = ["localhost", "127.0.0.1"]
    if PHONE:
        names += [n for n in (lan_ip(), local_name()) if n]
    return {f"{n}:{port}".lower() for n in names}
STATE: dict = {"stamp": None, "close": None, "idx": None, "meta": None}


def refresh() -> None:
    """Load the scan's saved data, again whenever a new scan has replaced it."""
    files = [CACHE / "prices.pkl", CACHE / "nse_indices.pkl", OUT / "signals.json"]
    if not files[0].exists():
        raise RuntimeError("There is no scan data yet. Run signals/run.sh first.")
    stamp = tuple(f.stat().st_mtime if f.exists() else 0 for f in files)
    if stamp == STATE["stamp"]:
        return
    cached = pd.read_pickle(files[0])
    close, _ = trim_partial_session(cached["close"], cached["volume"])
    idx, _ = load_index_history(list(close.index), offline=True)
    STATE.update(stamp=stamp, close=close, idx=idx, meta=portfolio.meta_from_outputs(OUT, CACHE))


def current(lots: list[dict]) -> dict:
    return _clean(portfolio.compute(lots, STATE["close"], STATE["idx"], STATE["meta"]))


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # keep the terminal quiet
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")  # always show the newest report
        super().end_headers()

    def _json(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _allowed(self) -> bool:
        """Answer only this computer or, with --phone, a device on the same local network that
        asked for this computer by its own address. Anything else gets nothing."""
        try:
            who = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        near = who.is_loopback or (PHONE and (who.is_private or who.is_link_local))
        return near and (self.headers.get("Host") or "").lower() in our_hosts(self.server.server_address[1])

    def _from_this_page(self) -> bool:
        """Only accept changes sent by the report page itself, not by some other website."""
        ours = our_hosts(self.server.server_address[1])
        origin = self.headers.get("Origin")
        return (self._allowed()
                and (origin is None or origin.lower() in {f"http://{h}" for h in ours})
                and (self.headers.get("Content-Type") or "").split(";")[0].strip() == "application/json")

    def do_GET(self):
        if not self._allowed():
            return self._json(403, {"error": "Request refused."})
        path = self.path.split("?")[0]
        if path == "/":
            self.send_response(302)
            self.send_header("Location", "/report.html")
            self.end_headers()
        elif path == "/api/portfolio":
            try:
                with LOCK:
                    refresh()
                    self._json(200, {"portfolio": current(portfolio.load_lots())})
            except RuntimeError as exc:
                self._json(503, {"error": str(exc)})
        else:
            super().do_GET()

    def do_POST(self):
        action = self.path.split("?")[0].removeprefix("/api/portfolio/")
        if action not in ("add", "sell", "remove"):
            return self._json(404, {"error": "Unknown request."})
        if not self._from_this_page():
            return self._json(403, {"error": "Request refused."})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(size)) if 0 < size <= 10_000 else None
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"error": "The request could not be read."})
        try:
            with LOCK:
                refresh()
                close = STATE["close"]
                try:
                    day = dt.date.fromisoformat(str(body["date"])) if body.get("date") else close.index[-1].date()
                except ValueError:
                    raise ValueError("That date could not be read.") from None
                lots = portfolio.load_lots()
                if action == "add":
                    amount = body.get("amount")
                    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
                        raise ValueError("The amount must be a number above zero.")
                    portfolio.add_lot(lots, close, str(body.get("symbol") or ""), float(amount), day,
                                      str(body.get("note") or ""))
                elif action == "sell":
                    portfolio.sell_lot(lots, close, body.get("id"), day)
                else:
                    portfolio.remove_lot(lots, body.get("id"))
                portfolio.save_lots(lots)
                self._json(200, {"portfolio": current(lots)})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except RuntimeError as exc:
            self._json(503, {"error": str(exc)})


def main() -> int:
    ap = argparse.ArgumentParser(description="Serve the signal report locally, with an editable mock portfolio.")
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--open", action="store_true", help="open the report in the default browser")
    ap.add_argument("--phone", action="store_true",
                    help="also answer phones and other devices on the same Wi-Fi (they can edit the mock portfolio too)")
    args = ap.parse_args()
    global PHONE
    PHONE = args.phone
    OUT.mkdir(exist_ok=True)
    url = f"http://localhost:{args.port}/report.html"
    try:
        server = ThreadingHTTPServer(("0.0.0.0" if PHONE else "127.0.0.1", args.port),
                                     partial(Handler, directory=str(OUT)))
    except OSError:
        # Most likely this server is already running in another window.
        print(f"Port {args.port} is already in use. If the report is already being served, it is at {url}\n"
              f"Otherwise pick another port: signals/serve.sh --port {args.port + 1}", flush=True)
        if args.open:
            webbrowser.open(url)
        return 1
    print(f"Signal report: {url}   (Ctrl+C to stop)", flush=True)
    if PHONE:
        ip, name = lan_ip(), local_name()
        if not ip:
            print("On your phone: this computer is not on a local network right now, so nothing to open yet.", flush=True)
        else:
            print("On your phone (same Wi-Fi), open either of these:", flush=True)
            if name:
                print(f"  http://{name}:{args.port}/report.html   (keeps working if the address below changes)", flush=True)
            print(f"  http://{ip}:{args.port}/report.html", flush=True)
            print("Anyone on this Wi-Fi can open it and change the mock portfolio, so use it on your home network.\n"
                  "If macOS asks whether Python may accept incoming connections, allow it.", flush=True)
    if args.open:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
