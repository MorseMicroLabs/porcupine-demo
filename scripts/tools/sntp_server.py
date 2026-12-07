#!/usr/bin/env python3

"""Minimal SNTP server that serves the local system clock"""

import argparse
import socket
import struct
import time

from infuse_iot.commands import InfuseCommand

# Seconds between the NTP epoch (1900) and the Unix epoch (1970)
NTP_UNIX_OFFSET = 2208988800
NTP_PACKET = struct.Struct("!BBbbII4sQQQQ")
NTP_MODE_CLIENT = 3
NTP_MODE_SERVER = 4


def ntp_timestamp(unix_ns: int) -> int:
    """Convert nanoseconds since the Unix epoch to a 64 bit NTP timestamp"""
    seconds, nanoseconds = divmod(unix_ns, 1_000_000_000)
    fraction = (nanoseconds << 32) // 1_000_000_000
    return ((seconds + NTP_UNIX_OFFSET) << 32) | fraction


class SubCommand(InfuseCommand):
    @classmethod
    def add_parser(cls, parser: argparse.ArgumentParser):
        parser.add_argument(
            "--host", type=str, default="0.0.0.0", help="Address to listen on"
        )
        parser.add_argument(
            "--port", type=int, default=123, help="UDP port to listen on"
        )
        parser.add_argument(
            "--stratum",
            type=int,
            default=1,
            choices=range(1, 16),
            help="Advertised stratum",
        )
        parser.add_argument(
            "--quiet", action="store_true", help="Don't print each served request"
        )

    def __init__(self, args: argparse.Namespace):
        super().__init__(args)
        self._args = args
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind((args.host, args.port))

    def _response(self, request: bytes, rx_ns: int) -> bytes | None:
        if len(request) < NTP_PACKET.size:
            return None
        flags, _, poll, _, _, _, _, _, _, _, client_tx = NTP_PACKET.unpack_from(request)
        version = (flags >> 3) & 0x7
        if (flags & 0x7) != NTP_MODE_CLIENT or not 1 <= version <= 4:
            return None

        return NTP_PACKET.pack(
            (0 << 6) | (version << 3) | NTP_MODE_SERVER,
            self._args.stratum,
            poll,
            -20,  # Precision (~1 us)
            0,  # Root delay
            0,  # Root dispersion
            b"LOCL",  # Reference ID (uncalibrated local clock)
            ntp_timestamp(rx_ns),  # Reference timestamp
            client_tx,  # Originate timestamp (echoed for client validation)
            ntp_timestamp(rx_ns),  # Receive timestamp
            ntp_timestamp(time.time_ns()),  # Transmit timestamp
        )

    def run(self):
        host, port = self._sock.getsockname()
        print(f"SNTP server listening on {host}:{port}")
        while True:
            try:
                request, addr = self._sock.recvfrom(512)
            except ConnectionResetError:
                # Windows reports ICMP port unreachable from previous sends here
                continue
            rx_ns = time.time_ns()
            response = self._response(request, rx_ns)
            if response is None:
                continue
            self._sock.sendto(response, addr)
            if not self._args.quiet:
                stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(rx_ns / 1e9))
                print(f"{stamp} UTC: served {addr[0]}:{addr[1]}")

    def close(self):
        self._sock.close()
