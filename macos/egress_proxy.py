"""The sandbox's only way to the internet. Same refusals as vm/egress_proxy.py.

Public unicast IPv4 may pass. Loopback, private, link-local, Tailscale (100.64.0.0/10),
multicast, reserved, 25.0.0.0/8, port 25, IPv6, and this Mac's own addresses are refused.
The owner's internet switch is internet.json in the sandbox folder. The Windows proxy is
not changed and is not started here.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import select
import socket
import struct
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vm.egress_proxy import ALWAYS_BLOCKED, BLOCKED_PORTS, PUBLIC_DNS  # noqa: E402

HOST = "127.0.0.1"


def refused_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, own: set) -> str:
    if ip.version != 4:
        return "IPv6 is not carried"
    if ip in own or ip.is_loopback or ip.is_unspecified:
        return "this Mac"
    if not ip.is_global or any(ip in net for net in ALWAYS_BLOCKED):
        return "not a public internet address"
    return ""


def own_addresses() -> set:
    """Every IPv4 address of this Mac, on every interface.

    oMLX may listen on all of them: loopback, the LAN, Thunderbolt and Tailscale.
    A name lookup of the host alone misses those, so the adapters are read directly.
    """
    found = set()
    found.update(_ifaddrs())
    found.update(_command_addresses())
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(ipaddress.ip_address(info[4][0]))
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((PUBLIC_DNS[0], 53))
            found.add(ipaddress.ip_address(sock.getsockname()[0]))
    except OSError:
        pass
    return found


def _ifaddrs() -> set:
    """Addresses from getifaddrs. Empty when that call is not there."""
    import ctypes
    import ctypes.util

    libc_name = ctypes.util.find_library("c")
    if not libc_name:
        return set()
    libc = ctypes.CDLL(libc_name, use_errno=True)
    if not hasattr(libc, "getifaddrs"):
        return set()

    class Ifaddrs(ctypes.Structure):
        pass

    Ifaddrs._fields_ = [
        ("ifa_next", ctypes.POINTER(Ifaddrs)),
        ("ifa_name", ctypes.c_char_p),
        ("ifa_flags", ctypes.c_uint),
        ("ifa_addr", ctypes.c_void_p),
        ("ifa_netmask", ctypes.c_void_p),
        ("ifa_ifu", ctypes.c_void_p),
        ("ifa_data", ctypes.c_void_p),
    ]
    head = ctypes.POINTER(Ifaddrs)()
    if libc.getifaddrs(ctypes.byref(head)) != 0:
        return set()
    found = set()
    try:
        node = head
        while node:
            addr = node.contents.ifa_addr
            if addr:
                raw = ctypes.string_at(addr, 16)
                if sys.platform == "darwin":
                    family = raw[1]
                    packed = raw[4:8]
                else:
                    family = int.from_bytes(raw[0:2], sys.byteorder)
                    packed = raw[4:8]
                if family == socket.AF_INET:
                    found.add(ipaddress.IPv4Address(packed))
            node = node.contents.ifa_next
    finally:
        libc.freeifaddrs(head)
    return found


def _command_addresses() -> set:
    """A second reading, from ifconfig or ip, when those programs are there."""
    import re
    import subprocess

    found = set()
    commands = (["ifconfig"], ["ip", "-o", "-4", "addr", "show"])
    for command in commands:
        try:
            out = subprocess.run(command, capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        for match in re.finditer(r"\binet (\d+\.\d+\.\d+\.\d+)\b", out):
            found.add(ipaddress.ip_address(match.group(1)))
    return found


def resolve(name: str) -> ipaddress.IPv4Address:
    """Look the name up on public DNS only, and refuse a blocked answer."""
    packet = _query(name)
    last = "the name could not be looked up"
    for server in PUBLIC_DNS:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(3)
                sock.sendto(packet, (server, 53))
                data, _ = sock.recvfrom(2048)
        except OSError as error:
            last = str(error)
            continue
        for ip in _answers(data):
            why = refused_ip(ip, own_addresses())
            if why:
                raise OSError(f"{name} resolved to {ip}, which is refused ({why})")
            return ip
    raise OSError(last)


class Switch:
    def __init__(self, path: Path):
        self.path = path

    def on(self) -> bool:
        try:
            said = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return True
        except (OSError, ValueError):
            return False
        return said.get("on") is True


class Proxy(threading.Thread):
    def __init__(self, port: int, switch: Switch, parent: int):
        super().__init__(daemon=True)
        self.port = port
        self.switch = switch
        self.parent = parent
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((HOST, port))
        self.sock.listen(64)
        self.sock.settimeout(1)
        self.bound = self.sock.getsockname()[1]

    def run(self) -> None:
        while _alive(self.parent):
            try:
                client, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._one, args=(client,), daemon=True).start()

    def _one(self, client: socket.socket) -> None:
        client.settimeout(20)
        try:
            if not self.switch.on():
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                return
            head = _read_head(client)
            first, _, rest = head.partition(b"\r\n")
            parts = first.decode("latin1").split()
            if len(parts) < 2:
                return
            method, target = parts[0].upper(), parts[1]
            if method == "CONNECT":
                host, port = _host_port(target, 443)
                self._tunnel(client, host, port)
            else:
                host, port, path = _plain(target, rest)
                self._forward(client, host, port, method, path, rest)
        except Exception:
            with _suppress():
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        finally:
            client.close()

    def _connect(self, host: str, port: int) -> socket.socket:
        if port in BLOCKED_PORTS or not 1 <= port <= 65535:
            raise OSError("that port is not carried")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = resolve(host)
        why = refused_ip(ip, own_addresses())
        if why:
            raise OSError(why)
        remote = socket.create_connection((str(ip), port), 15)
        return remote

    def _tunnel(self, client: socket.socket, host: str, port: int) -> None:
        remote = self._connect(host, port)
        client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        _pipe(client, remote)

    def _forward(self, client, host, port, method, path, rest) -> None:
        remote = self._connect(host, port)
        remote.sendall(f"{method} {path} HTTP/1.1\r\n".encode() + rest)
        _pipe(client, remote)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=3128)
    parser.add_argument("--switch", type=Path, required=True)
    parser.add_argument("--parent", type=int, required=True)
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    proxy = Proxy(args.port, Switch(args.switch), args.parent)
    if args.record:
        args.record.parent.mkdir(parents=True, exist_ok=True)
        args.record.write_text(json.dumps({"pid": os.getpid(), "port": proxy.bound}), encoding="utf-8")
    proxy.start()
    while proxy.is_alive():
        proxy.join(1)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _read_head(sock: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        piece = sock.recv(4096)
        if not piece:
            break
        data += piece
        if len(data) > 16384:
            raise OSError("header too large")
    return data


def _host_port(text: str, default: int) -> tuple[str, int]:
    if text.startswith("["):
        raise OSError("IPv6 is not carried")
    host, _, port = text.partition(":")
    return host, int(port or default)


def _plain(target: str, rest: bytes) -> tuple[str, int, str]:
    if target.startswith("http://"):
        without = target[7:]
        hostport, _, path = without.partition("/")
        host, port = _host_port(hostport, 80)
        return host, port, "/" + path
    host = ""
    for line in rest.split(b"\r\n"):
        if line.lower().startswith(b"host:"):
            host = line.split(b":", 1)[1].decode().strip()
    host, port = _host_port(host, 80)
    return host, port, target


def _pipe(left: socket.socket, right: socket.socket) -> None:
    sockets = [left, right]
    try:
        while True:
            ready, _, _ = select.select(sockets, [], [], 60)
            if not ready:
                break
            for sock in ready:
                other = right if sock is left else left
                data = sock.recv(65536)
                if not data:
                    return
                other.sendall(data)
    finally:
        right.close()


def _query(name: str) -> bytes:
    header = struct.pack("!HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
    question = b"".join(bytes([len(part)]) + part.encode() for part in name.split(".")) + b"\x00"
    return header + question + struct.pack("!HH", 1, 1)


def _answers(data: bytes) -> list:
    if len(data) < 12:
        return []
    count = struct.unpack("!H", data[6:8])[0]
    at = 12
    # skip question
    while at < len(data) and data[at]:
        at += 1 + data[at]
    at += 5
    found = []
    for _ in range(count):
        if at >= len(data):
            break
        if data[at] & 0xC0 == 0xC0:
            at += 2
        else:
            while at < len(data) and data[at]:
                at += 1 + data[at]
            at += 1
        if at + 10 > len(data):
            break
        kind, _, _, length = struct.unpack("!HHIH", data[at:at + 10])
        at += 10
        if kind == 1 and length == 4 and at + 4 <= len(data):
            found.append(ipaddress.IPv4Address(data[at:at + 4]))
        at += length
    return found


class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return True


if __name__ == "__main__":
    main()
