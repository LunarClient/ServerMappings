"""
This module validates the status of Minecraft servers within ServerMappings. It sends each
server a Java Edition status request and prints whether it answered.
"""

import argparse
import json
import re
import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor

import dns.exception
import dns.resolver
from utils import get_all_servers

DEFAULT_PORT = 25565
PROTOCOL_VERSION = 47
TIMEOUT_SECONDS = 8
ATTEMPTS = 3
WORKERS = 32


class PingError(Exception):
    """A failed ping, tagged with the stage that failed."""

    def __init__(self, stage: str, detail: str):
        super().__init__(f"{stage}: {detail}")
        self.stage = stage


def write_varint(value: int) -> bytes:
    out = bytearray()
    value &= 0xFFFFFFFF
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def build_packet(packet_id: int, payload: bytes) -> bytes:
    body = write_varint(packet_id) + payload
    return write_varint(len(body)) + body


def read_exact(sock: socket.socket, length: int) -> bytes:
    data = bytearray()
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise PingError("read", "connection closed by server")
        data.extend(chunk)
    return bytes(data)


def read_varint(sock: socket.socket) -> int:
    value = 0
    for i in range(5):
        byte = read_exact(sock, 1)[0]
        value |= (byte & 0x7F) << (7 * i)
        if not byte & 0x80:
            return value
    raise PingError("parse", "varint too long")


def resolve(address: str) -> tuple[str, int, str, int]:
    """
    Resolve an address the way the vanilla client does: an explicit port skips the SRV lookup,
    and an SRV record replaces the host and port. Returns the host and port to connect to, and
    the host and port to send in the handshake.
    """
    host, _, port_str = address.rpartition(":") if ":" in address else (address, "", "")
    if port_str:
        port = int(port_str)
        return host, port, host, port

    try:
        records = dns.resolver.resolve(f"_minecraft._tcp.{host}", "SRV", lifetime=TIMEOUT_SECONDS)
        record = min(records, key=lambda r: (r.priority, -r.weight))
        return str(record.target).rstrip("."), record.port, host, DEFAULT_PORT
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers):
        return host, DEFAULT_PORT, host, DEFAULT_PORT
    except dns.exception.DNSException as e:
        raise PingError("srv", f"SRV lookup failed ({type(e).__name__})") from e


def ping(address: str) -> dict:
    """Send a status request to an address and return the parsed status response."""
    connect_host, connect_port, handshake_host, handshake_port = resolve(address)

    try:
        sock = socket.create_connection((connect_host, connect_port), timeout=TIMEOUT_SECONDS)
    except socket.gaierror as e:
        raise PingError("dns", f"{connect_host} does not resolve") from e
    except OSError as e:
        raise PingError("connect", f"{connect_host}:{connect_port} {type(e).__name__} {e}") from e

    with sock:
        handshake = (
            write_varint(PROTOCOL_VERSION)
            + write_varint(len(handshake_host.encode()))
            + handshake_host.encode()
            + struct.pack(">H", handshake_port)
            + write_varint(1)
        )
        # Many anti-bot proxies drop connections whose packets arrive split across
        # TCP segments, so the handshake and status request go out in a single write.
        try:
            sock.sendall(build_packet(0x00, handshake) + build_packet(0x00, b""))
            data = read_exact(sock, read_varint(sock))
        except PingError:
            raise
        except OSError as e:
            raise PingError("read", f"{type(e).__name__} {e}") from e

    if not data or data[0] != 0x00:
        raise PingError("parse", "response is not a status packet")
    offset = 1
    while offset < len(data) and data[offset] & 0x80:
        offset += 1
    try:
        status = json.loads(data[offset + 1:].decode("utf-8", "replace"))
    except ValueError as e:
        raise PingError("parse", "status response is not JSON") from e
    if not isinstance(status, dict):
        raise PingError("parse", "status response is not a JSON object")
    return status


def ping_with_retries(address: str) -> dict:
    for attempt in range(ATTEMPTS):
        try:
            return ping(address)
        except PingError as e:
            if e.stage == "dns" or attempt == ATTEMPTS - 1:
                raise
            time.sleep(1 + attempt)
    raise AssertionError("unreachable")


def motd_text(description) -> str:
    if isinstance(description, str):
        return description
    if isinstance(description, dict):
        return str(description.get("text", "")) + motd_text(description.get("extra") or [])
    if isinstance(description, list):
        return "".join(motd_text(part) for part in description)
    return ""


def describe(status: dict) -> str:
    players = status.get("players") if isinstance(status.get("players"), dict) else {}
    version = status.get("version") if isinstance(status.get("version"), dict) else {}
    motd = " ".join(re.sub("\u00a7.", "", motd_text(status.get("description"))).split())
    return (
        f"{players.get('online', '?')}/{players.get('max', '?')} players, "
        f"version {version.get('name', '?')!r}, motd {motd[:120]!r}"
    )


def check_server(server: dict) -> tuple[bool, str, str]:
    """Ping a server's primary address, then its other addresses. Returns (ok, address, detail)."""
    primary = server.get("primaryAddress") or server["addresses"][0]
    addresses = [primary] + [a for a in server.get("addresses", []) if a != primary]
    errors = []
    for address in addresses:
        try:
            status = ping_with_retries(address)
        except Exception as e:
            errors.append(f"{address} ({e if isinstance(e, PingError) else f'error: {type(e).__name__} {e}'})")
            continue
        detail = describe(status)
        if address != primary:
            detail += f"; primary address failed: {errors[0]}"
        return True, address, detail
    return False, primary, "; ".join(errors)


def main():
    """
    Main function to parse arguments and ping servers.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--servers_dir", required=True, type=str)
    parser.add_argument("--inactive_file", required=True, type=str)
    args = parser.parse_args()

    # Load server mappings JSON
    servers = sorted(get_all_servers(args.servers_dir, args.inactive_file, False), key=lambda s: s["id"])

    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(check_server, servers))

    failed = 0
    alternate = 0
    for server, (ok, address, detail) in zip(servers, results):
        if ok:
            if address != (server.get("primaryAddress") or server["addresses"][0]):
                alternate += 1
            print("\u2705", f"Succesfully pinged {server['name']} at {address}")
        else:
            failed += 1
            print("\u274C", f"Failed to ping {server['name']} at {address}")
        print(f"    {detail}")

    print(
        f"\n{len(servers) - failed}/{len(servers)} servers answered "
        f"({alternate} only on a non-primary address), {failed} failed"
    )


if __name__ == "__main__":
    main()
