#!/usr/bin/env python3
import base64
import os
import select
import socket
import sys
from urllib.parse import unquote, urlparse


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except BlockingIOError:
            select.select([], [fd], [], 60)
            continue
        view = view[written:]


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: tailscale_connect.py HOST PORT", file=sys.stderr)
        return 2
    host, port = sys.argv[1], int(sys.argv[2])

    proxy_url = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not proxy_url:
        print("HTTPS_PROXY is not set", file=sys.stderr)
        return 2
    parsed = urlparse(proxy_url)
    if not parsed.hostname:
        print("HTTPS_PROXY has no host", file=sys.stderr)
        return 2

    proxy_port = int(os.environ.get("TAILSCALE_PROXY_PORT", "3130"))
    sock = socket.create_connection((parsed.hostname, proxy_port), timeout=20)
    lines = [
        f"CONNECT {host}:{port} HTTP/1.1",
        f"Host: {host}:{port}",
        "Proxy-Connection: Keep-Alive",
    ]
    if parsed.username:
        user = unquote(parsed.username)
        password = unquote(parsed.password or "")
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        lines.append(f"Proxy-Authorization: Basic {token}")
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())

    response = b""
    while b"\r\n\r\n" not in response:
        chunk = sock.recv(4096)
        if not chunk:
            print("proxy closed during CONNECT", file=sys.stderr)
            return 1
        response += chunk
        if len(response) > 65536:
            print("proxy response too large", file=sys.stderr)
            return 1
    header, _, rest = response.partition(b"\r\n\r\n")
    status = header.splitlines()[0].decode(errors="replace") if header else ""
    if " 200 " not in f" {status} " and not status.endswith(" 200"):
        print(f"proxy CONNECT failed: {status}", file=sys.stderr)
        return 1
    if rest:
        write_all(1, rest)

    sock.setblocking(False)
    stdin_fd = sys.stdin.buffer.fileno()
    os.set_blocking(stdin_fd, False)
    open_fds = {stdin_fd, sock.fileno()}
    while open_fds:
        readable, _, _ = select.select(list(open_fds), [], [], 60)
        if not readable:
            continue
        for fd in readable:
            try:
                data = os.read(fd, 65536) if fd == stdin_fd else sock.recv(65536)
            except BlockingIOError:
                continue
            if not data:
                open_fds.discard(fd)
                if fd == stdin_fd:
                    try:
                        sock.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                continue
            if fd == stdin_fd:
                view = memoryview(data)
                while view:
                    _, writable, _ = select.select([], [sock], [], 60)
                    if not writable:
                        continue
                    try:
                        sent = sock.send(view)
                    except BlockingIOError:
                        continue
                    view = view[sent:]
            else:
                write_all(1, data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
