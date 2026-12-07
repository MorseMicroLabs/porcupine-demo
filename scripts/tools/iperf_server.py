#!/usr/bin/env python3

"""Minimal iperf 2 server for Zephyr zperf uploads (UDP and TCP)"""

import argparse
import dataclasses
import socket
import struct
import sys
import threading
import time

from infuse_iot.commands import InfuseCommand

# struct zperf_udp_datagram: id, tv_sec, tv_usec, id2 (upper bits of 64 bit sequence numbers)
UDP_DATAGRAM = struct.Struct("!iIII")
# struct zperf_server_hdr: flags, total_len1, total_len2, stop_sec, stop_usec, error_cnt,
#                          outorder_cnt, datagrams, jitter1, jitter2
SERVER_HDR = struct.Struct("!iIIiiiiiii")
FLAGS_VERSION1 = -0x80000000  # 0x80000000 as a signed 32 bit value
# Sessions without traffic for this long are reported as incomplete and discarded
UDP_SESSION_TIMEOUT_S = 10.0
# Completed sessions are kept so that retransmitted FIN packets are answered
UDP_COMPLETED_RETAIN_S = 30.0


def rate_str(num_bytes: int, duration_s: float) -> str:
    kbps = 8 * num_bytes / duration_s / 1000 if duration_s > 0 else 0.0
    return f"{kbps / 1000:.3f} Mbps" if kbps >= 1000 else f"{kbps:.1f} kbps"


def log(msg: str):
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


@dataclasses.dataclass
class UdpSession:
    start: float
    last_rx: float
    datagrams: int = 0
    length: int = 0
    next_id: int = 0
    lost: int = 0
    outorder: int = 0
    jitter_us: float = 0.0
    last_transit_us: int | None = None
    report: bytes | None = None

    def receive(
        self, now: float, datagram_id: int, tv_sec: int, tv_usec: int, length: int
    ):
        self.last_rx = now
        self.datagrams += 1
        self.length += length

        # RFC 1889 jitter, the clock offset between client and server cancels out
        transit_us = int(now * 1_000_000) - (tv_sec * 1_000_000 + tv_usec)
        if self.last_transit_us is not None:
            self.jitter_us += (
                abs(transit_us - self.last_transit_us) - self.jitter_us
            ) / 16
        self.last_transit_us = transit_us

        if datagram_id == self.next_id:
            self.next_id += 1
        elif datagram_id > self.next_id:
            self.lost += datagram_id - self.next_id
            self.next_id = datagram_id + 1
        else:
            # Arrived late, it was previously counted as lost
            self.outorder += 1
            self.lost = max(0, self.lost - 1)

    def finish(self, now: float, sent: int, fin_header: bytes) -> bytes:
        # Packets at the end of the test that never arrived
        if sent > self.next_id:
            self.lost += sent - self.next_id
            self.next_id = sent
        duration_us = int((now - self.start) * 1_000_000)
        jitter_us = int(self.jitter_us)
        self.report = fin_header + SERVER_HDR.pack(
            FLAGS_VERSION1,
            (self.length >> 32) & 0xFFFFFFFF,
            self.length & 0xFFFFFFFF,
            duration_us // 1_000_000,
            duration_us % 1_000_000,
            self.lost,
            self.outorder,
            self.datagrams,
            jitter_us // 1_000_000,
            jitter_us % 1_000_000,
        )
        return self.report

    def summary(self, sent: int | None = None) -> str:
        duration = self.last_rx - self.start
        total = sent if sent is not None else self.next_id
        loss = (
            f"{self.lost}/{total} lost ({100 * self.lost / total:.2f}%)"
            if total
            else "0 lost"
        )
        return (
            f"{self.datagrams} datagrams, {self.length} bytes in {duration:.2f}s = {rate_str(self.length, duration)}, "
            f"{loss}, {self.outorder} out of order, jitter {self.jitter_us / 1000:.2f} ms"
        )


class SubCommand(InfuseCommand):
    @classmethod
    def add_parser(cls, parser: argparse.ArgumentParser):
        parser.add_argument(
            "--host", type=str, default="0.0.0.0", help="Address to listen on"
        )
        parser.add_argument(
            "--port", type=int, default=5001, help="UDP and TCP port to listen on"
        )
        proto = parser.add_mutually_exclusive_group()
        proto.add_argument(
            "--udp-only", action="store_true", help="Don't accept TCP connections"
        )
        proto.add_argument(
            "--tcp-only", action="store_true", help="Don't accept UDP datagrams"
        )

    def __init__(self, args: argparse.Namespace):
        super().__init__(args)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._udp: socket.socket | None = None
        self._tcp: socket.socket | None = None
        if not args.tcp_only:
            self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._udp.bind((args.host, args.port))
            self._udp.settimeout(0.5)
        if not args.udp_only:
            self._tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if sys.platform != "win32":
                # On Windows this would allow other processes to steal the port
                self._tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._tcp.bind((args.host, args.port))
            self._tcp.listen()
            self._tcp.settimeout(0.5)
        self._address = f"{args.host}:{args.port}"

    def _udp_loop(self):
        assert self._udp is not None
        sessions: dict[tuple[str, int], UdpSession] = {}
        while not self._stop.is_set():
            try:
                data, addr = self._udp.recvfrom(65536)
            except TimeoutError:
                data, addr = b"", None
            except ConnectionResetError:
                # Windows reports ICMP port unreachable from previous sends here
                continue
            now = time.monotonic()

            # Expire idle sessions
            for key, session in list(sessions.items()):
                idle = now - session.last_rx
                if session.report is None and idle > UDP_SESSION_TIMEOUT_S:
                    log(
                        f"UDP {key[0]}:{key[1]} timed out without FIN: {session.summary()}"
                    )
                    del sessions[key]
                elif session.report is not None and idle > UDP_COMPLETED_RETAIN_S:
                    del sessions[key]

            if addr is None or len(data) < UDP_DATAGRAM.size:
                continue
            datagram_id, tv_sec, tv_usec, _ = UDP_DATAGRAM.unpack_from(data)
            session = sessions.get(addr)

            if datagram_id < 0:
                # FIN, the ID is the negated number of datagrams sent
                if session is None:
                    # Unknown session (e.g. a liveness probe), answer with empty statistics like the
                    # Zephyr zperf receiver does
                    empty = SERVER_HDR.pack(FLAGS_VERSION1, 0, 0, 0, 0, 0, 0, 0, 0, 0)
                    self._udp.sendto(data[: UDP_DATAGRAM.size] + empty, addr)
                    continue
                if session.report is None:
                    report = session.finish(
                        now, -datagram_id, data[: UDP_DATAGRAM.size]
                    )
                    log(
                        f"UDP {addr[0]}:{addr[1]} complete: {session.summary(-datagram_id)}"
                    )
                else:
                    # Our earlier report was lost, the client retransmitted the FIN
                    report = session.report
                self._udp.sendto(report, addr)
                continue

            if (
                session is None
                or session.report is not None
                or (datagram_id == 0 and session.datagrams > 0)
            ):
                # Zephyr numbers datagrams from 0, iperf 2 from 1
                session = UdpSession(
                    start=now,
                    last_rx=now,
                    next_id=datagram_id if datagram_id <= 1 else 0,
                )
                sessions[addr] = session
                log(f"UDP {addr[0]}:{addr[1]} started")
            session.receive(now, datagram_id, tv_sec, tv_usec, len(data))

    def _tcp_loop(self):
        assert self._tcp is not None
        while not self._stop.is_set():
            try:
                conn, addr = self._tcp.accept()
            except TimeoutError:
                continue
            thread = threading.Thread(
                target=self._tcp_session, args=(conn, addr), daemon=True
            )
            thread.start()

    def _tcp_session(self, conn: socket.socket, addr: tuple[str, int]):
        log(f"TCP {addr[0]}:{addr[1]} connected")
        start = time.monotonic()
        total = 0
        conn.settimeout(UDP_SESSION_TIMEOUT_S)
        reason = "complete"
        with conn:
            while not self._stop.is_set():
                try:
                    data = conn.recv(65536)
                except TimeoutError:
                    reason = "timed out"
                    break
                except OSError as e:
                    reason = f"failed ({e})"
                    break
                if not data:
                    break
                total += len(data)
        duration = time.monotonic() - start
        log(
            f"TCP {addr[0]}:{addr[1]} {reason}: {total} bytes in {duration:.2f}s = {rate_str(total, duration)}"
        )

    def run(self):
        protocols = []
        if self._udp is not None:
            self._threads.append(
                threading.Thread(target=self._udp_loop, name="udp", daemon=True)
            )
            protocols.append("UDP")
        if self._tcp is not None:
            self._threads.append(
                threading.Thread(target=self._tcp_loop, name="tcp", daemon=True)
            )
            protocols.append("TCP")
        for thread in self._threads:
            thread.start()
        log(f"iperf server listening on {self._address} ({'/'.join(protocols)})")
        while all(thread.is_alive() for thread in self._threads):
            time.sleep(0.5)

    def close(self):
        self._stop.set()
        for thread in self._threads:
            thread.join(1.0)
        for sock in (self._udp, self._tcp):
            if sock is not None:
                sock.close()
