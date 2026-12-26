"""Tailscale Serve entry for the macOS window.

The window itself stays on 127.0.0.1. Tailscale Serve, when the owner switches it on, forwards
https on the tailnet to this entry on 127.0.0.1:47630. The entry accepts only a connection from
this Mac, only the Tailscale name as Host, and only a device that has given the one-time code
shown on the Mac. It then passes the request to the window with the window's own key.

This is the same path upstream uses: Tailscale Serve to a local listener, never a bind on
0.0.0.0. The Windows device list is not this program; a device is allowed by the code.
"""

from __future__ import annotations

import argparse
import hmac
import http.client
import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ENTRY = ("127.0.0.1", 47630)
COOKIE = "ph_device"


class Entry(ThreadingHTTPServer):
    def __init__(self, ui_port: int, token: str, host: str, code: str, allowed: Path):
        super().__init__(ENTRY, Handler)
        self.ui_port = ui_port
        self.token = token
        self.host = host
        self.code = code
        self.allowed = allowed
        self.devices = set(json.loads(allowed.read_text())) if allowed.is_file() else set()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _handle(self):
        server: Entry = self.server  # type: ignore
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return self._deny()
        host = self.headers.get("Host", "")
        if host not in (server.host, f"{server.host}:443"):
            return self._deny()
        device = self._cookie()
        if device not in server.devices:
            return self._ask(server)
        self._forward(server)

    def _ask(self, server: Entry):
        query = parse_qs(urlsplit(self.path).query)
        given = (query.get("code") or [""])[0]
        if given and hmac.compare_digest(given, server.code):
            device = secrets.token_hex(16)
            server.devices.add(device)
            server.allowed.write_text(json.dumps(sorted(server.devices)))
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", f"{COOKIE}={device}; Path=/; HttpOnly; Secure; SameSite=Strict")
            self.end_headers()
            return
        page = (
            "<!doctype html><meta charset=utf-8><title>Allow this device</title>"
            "<p>This device is not allowed yet. On the Mac, read the code from the remote-access "
            "window, then open this address again with ?code=THATCODE</p>"
        ).encode()
        self.send_response(403)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def _forward(self, server: Entry):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        conn = http.client.HTTPConnection("127.0.0.1", server.ui_port, timeout=60)
        headers = {
            "Host": f"127.0.0.1:{server.ui_port}",
            "Cookie": f"window_{server.ui_port}={server.token}",
            "X-Window-Token": server.token,
            "Origin": f"http://127.0.0.1:{server.ui_port}",
        }
        if self.headers.get("Content-Type"):
            headers["Content-Type"] = self.headers["Content-Type"]
        conn.request(self.command, self.path, body=body, headers=headers)
        answer = conn.getresponse()
        data = answer.read()
        self.send_response(answer.status)
        for key, value in answer.getheaders():
            if key.lower() not in ("transfer-encoding", "connection", "set-cookie"):
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        conn.close()

    def _cookie(self) -> str:
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE:
                return value
        return ""

    def _deny(self):
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ui-port", type=int, required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--code-file", type=Path, required=True)
    parser.add_argument("--allowed", type=Path, required=True)
    args = parser.parse_args()
    token = args.token_file.read_text(encoding="utf-8").strip()
    code = args.code_file.read_text(encoding="utf-8").strip()
    Entry(args.ui_port, token, args.host, code, args.allowed).serve_forever()


if __name__ == "__main__":
    main()
