"""Check the macOS port's limits. Safe to run on Linux for the parts that do not need macOS."""

from __future__ import annotations

import ipaddress
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from macos import egress_proxy  # noqa: E402
from vm.egress_proxy import ALWAYS_BLOCKED  # noqa: E402

failures = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("ok  " if ok else "FAIL") + f" {name}" + (f": {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def main() -> int:
    own = egress_proxy.own_addresses()
    listed = _listed_addresses()
    check("this machine's addresses were read", bool(own), "no interface address")
    check("adapters were read directly", bool(egress_proxy._ifaddrs()), "getifaddrs returned none")
    missing = sorted(listed - {str(address) for address in own})
    check("every interface address is treated as this machine", not missing, ", ".join(missing))
    for address in sorted(own, key=str):
        why = egress_proxy.refused_ip(address, own)
        check(f"refuse own address {address}", bool(why), why or "accepted")
    disguised = ipaddress.ip_address("8.8.8.8")
    check(
        "refuse a public address that belongs to this machine",
        bool(egress_proxy.refused_ip(disguised, {disguised})),
    )
    check(
        "a public address that is not this machine stays allowed",
        egress_proxy.refused_ip(disguised, set()) == "",
    )
    blocked = [
        "127.0.0.1", "192.168.1.1", "192.168.0.1", "192.168.1.50", "192.168.1.51",
        "10.0.0.2", "10.0.0.3", "10.0.0.1",
        "100.64.0.1", "100.101.102.103", "169.254.1.1", "172.16.0.1",
    ]
    for text in blocked:
        why = egress_proxy.refused_ip(ipaddress.ip_address(text), own)
        check(f"refuse {text}", bool(why), why or "accepted")
    check("public address is not refused by the range check",
          egress_proxy.refused_ip(ipaddress.ip_address("1.1.1.1"), own) == "")
    for net in ("192.168.0.0/16", "10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16"):
        check(f"upstream blocks {net}", any(str(item) == net for item in ALWAYS_BLOCKED))

    home_ssh = Path.home() / ".ssh"
    # The policy test does not enter the sandbox. It records whether the owner's key folder exists.
    check("owner key folder is outside the sandbox workspace",
          not str(home_ssh).startswith(str(ROOT / "sandbox")))

    switch = Path(tempfile.mkdtemp()) / "internet.json"
    switch.write_text('{"on": true}', encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "macos" / "egress_proxy.py"),
         "--port", "0", "--switch", str(switch), "--parent", str(os.getpid())],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    # Port 0 is not supported by the proxy bind as written when the caller needs the port.
    # Start again on a free port chosen here.
    proc.terminate()
    proc.wait(timeout=5)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "macos" / "egress_proxy.py"),
         "--port", str(port), "--switch", str(switch), "--parent", str(os.getpid())],
    )
    time.sleep(0.4)
    try:
        check("LAN address refused by the proxy", _connect_refused(port, "192.168.1.1", 80))
        check("Tailscale address refused by the proxy", _connect_refused(port, "100.64.0.1", 80))
        check("loopback refused by the proxy", _connect_refused(port, "127.0.0.1", 80))
        check("model server port refused on loopback", _connect_refused(port, "127.0.0.1", 8000))
        for address in sorted(own, key=str):
            check(
                f"model server port refused on own address {address}",
                _connect_refused(port, str(address), 8000),
            )
        for address in ("192.168.1.50", "192.168.1.51", "10.0.0.3", "100.101.102.103"):
            check(
                f"model server port refused on {address}",
                _connect_refused(port, address, 8000),
            )
        public = _connect_public(port)
        check("public internet reachable through the proxy", public, "no public connection")
        switch.write_text('{"on": false}', encoding="utf-8")
        check("internet switch off refuses a public connection",
              _connect_refused(port, "1.1.1.1", 443))
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    from harness.sandbox_world import _write_profile
    from types import SimpleNamespace

    life = Path(tempfile.mkdtemp())
    (life / "world").mkdir()
    (life / "data").mkdir()
    settings = SimpleNamespace(
        model_file=None,
        world_dir=life / "world",
        data_dir=life / "data",
    )
    _write_profile(life, settings)
    profile = (life / "sandbox" / "sandbox.sb").read_text(encoding="utf-8")
    check(
        "sandbox may open only the proxy",
        '(remote ip "localhost:3128")' in profile and "(deny network*)" in profile,
    )

    from macos import local_server
    from harness.endpoint import origin

    check("default local server is loopback", local_server.DEFAULT_URL == "http://127.0.0.1:8000/v1")
    try:
        origin("http://192.168.1.50:8000/v1")
        loopback_only = False
    except ValueError:
        loopback_only = True
    check("the harness accepts the model server on loopback only", loopback_only)
    rows = [{"id": "huihui-qwen"}]
    check("one listed model is taken from /v1/models", local_server.choose(rows, "")["id"] == "huihui-qwen")
    try:
        local_server.choose([{"id": "a"}, {"id": "b"}], "")
        listed_models = False
    except SystemExit as error:
        listed_models = "a" in str(error) and "b" in str(error)
    check("several models are listed when none was named", listed_models)
    check(
        "a reported loaded window is used",
        local_server.context_of({"loaded_context_length": 65536}, "") == 65536,
    )
    check(
        "a training maximum is not taken as the loaded window",
        local_server.context_of({"max_model_len": 131072}, "") == 32768,
    )
    _check_model_list(local_server)
    _check_sealed_key(local_server)
    _check_life_profile(local_server)

    if sys.platform == "darwin":
        check("sandbox-exec is present", Path("/usr/bin/sandbox-exec").is_file())
    else:
        print("note  sandbox-exec, the sandbox user, launchd and Metal were not run: this is not macOS")

    if failures:
        print(f"{len(failures)} check(s) failed")
        return 1
    print("selftest passed")
    return 0


def _listed_addresses() -> set[str]:
    import re

    found = set()
    for command in (["ifconfig"], ["ip", "-o", "-4", "addr", "show"]):
        try:
            out = subprocess.run(command, capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        for match in re.finditer(r"\binet (\d+\.\d+\.\d+\.\d+)\b", out):
            found.add(match.group(1))
    return found


def _check_model_list(local_server) -> None:
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/v1/models":
                self.send_error(404)
                return
            if self.headers.get("Authorization") != "Bearer test-key":
                self.send_response(401)
                self.end_headers()
                return
            body = json.dumps({"data": [{"id": "huihui-qwen", "loaded_context_length": 32768}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = __import__("threading").Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    try:
        rows = local_server.models(url, "test-key")
        check("GET /v1/models returns the served model id", rows and rows[0]["id"] == "huihui-qwen")
        try:
            local_server.models(url, "")
            refused = False
        except SystemExit:
            refused = True
        check("a missing model key is refused", refused)
    finally:
        server.shutdown()
        server.server_close()


def _check_sealed_key(local_server) -> None:
    home = tempfile.mkdtemp()
    saved = {name: os.environ.get(name) for name in ("HOME", "HARNESS_MODEL_API_KEY", "PERSISTENCE_API_KEY", "OMLX_API_KEY")}
    os.environ["HOME"] = home
    for name in ("HARNESS_MODEL_API_KEY", "PERSISTENCE_API_KEY", "OMLX_API_KEY"):
        os.environ.pop(name, None)
    try:
        local_server.seal_key("test-key")
        sealed = local_server.key_path().read_bytes()
        check("the model key is not stored in plain text", b"test-key" not in sealed)
        check("the sealed model key can be read again", local_server.read_key() == "test-key")
        check("the sealed key file is private", (local_server.key_path().stat().st_mode & 0o077) == 0)
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _check_life_profile(local_server) -> None:
    from harness.life_folder import life_settings, make_new_life

    folder = Path(tempfile.mkdtemp()) / "life"
    make_new_life(folder)
    local_server.write_life(folder / "life.toml", "http://127.0.0.1:8000/v1", "huihui-qwen", 32768)
    settings = life_settings(folder)
    check("the life uses the OpenAI route", settings.inference == "openai")
    check("the life calls the loopback model server", settings.server_url == "http://127.0.0.1:8000/v1")
    check("the life uses the model id from the server", settings.model == "huihui-qwen")
    check("the life uses the sandbox", settings.world == "sandbox")
    text = (folder / "life.toml").read_text(encoding="utf-8")
    check("the life file does not hold a model key", "test-key" not in text and "api_key" not in text)


def _connect_refused(port: int, host: str, dest: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), 5) as sock:
            sock.sendall(f"CONNECT {host}:{dest} HTTP/1.1\r\nHost: {host}:{dest}\r\n\r\n".encode())
            answer = sock.recv(200)
        return b"200" not in answer.split(b"\r\n", 1)[0]
    except OSError:
        return True


def _connect_public(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), 8) as sock:
            sock.sendall(b"CONNECT 1.1.1.1:443 HTTP/1.1\r\nHost: 1.1.1.1:443\r\n\r\n")
            answer = sock.recv(200)
        return b"200" in answer.split(b"\r\n", 1)[0]
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(main())
