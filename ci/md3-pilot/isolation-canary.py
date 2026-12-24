#!/usr/bin/env python3
"""Tiny loopback-only TCP listener used as a host reachability canary.

The emulator external firewall must block the target app from reaching the
host gateway (10.0.2.2), which maps to this runner's loopback.  The listener
only counts accepted connections; it never reads payloads or stores data.
"""
from __future__ import annotations

import argparse
import pathlib
import socket


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port-file", type=pathlib.Path, required=True)
    parser.add_argument("--hit-file", type=pathlib.Path, required=True)
    args = parser.parse_args()

    args.port_file.parent.mkdir(parents=True, exist_ok=True)
    args.hit_file.parent.mkdir(parents=True, exist_ok=True)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    server.settimeout(0.2)
    args.port_file.write_text(f"{server.getsockname()[1]}\n", encoding="utf-8")
    hits = 0
    args.hit_file.write_text("0\n", encoding="utf-8")
    try:
        while True:
            try:
                connection, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            hits += 1
            args.hit_file.write_text(f"{hits}\n", encoding="utf-8")
            try:
                connection.close()
            except OSError:
                pass
    finally:
        server.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
