#!/usr/bin/env python3

"""Minimal CoAP server (RFC 7252) serving files from a directory with block-wise GET (RFC 7959)

With `--key`, requests are only accepted over DTLS with the PSK that Infuse-IoT devices derive
for CoAP from their device key, as required by the `coap_download` RPC.
"""

import argparse
import importlib.util
import pathlib
import queue
import random
import socket
import struct
import sys
import threading
import time
import types

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from infuse_iot.commands import InfuseCommand
from infuse_iot.common import InfuseType
from infuse_iot.definitions.rpc import security_state
from infuse_iot.epacket.packet import Auth
from infuse_iot.generated.tdf_definitions import readings
from infuse_iot.rpc_client import RpcClient
from infuse_iot.socket_comms import (
    ClientNotificationEpacketReceived,
    GatewayRequestConnectionRequest,
    LocalClientMux,
    default_multicast_address,
)
from infuse_iot.tdf import TDF
from infuse_iot.util.argparse import ValidDir, ValidFile
from infuse_iot.util.crypto import hkdf_derive

COAP_VERSION = 1
TYPE_CON, TYPE_NON, TYPE_ACK, TYPE_RST = range(4)

CODE_EMPTY = 0x00
CODE_GET = 0x01
CODE_CONTENT = (2 << 5) | 5
CODE_BAD_REQUEST = (4 << 5) | 0
CODE_BAD_OPTION = (4 << 5) | 2
CODE_NOT_FOUND = (4 << 5) | 4
CODE_METHOD_NOT_ALLOWED = (4 << 5) | 5

OPTION_URI_PATH = 11
OPTION_CONTENT_FORMAT = 12
OPTION_BLOCK2 = 23
OPTION_SIZE2 = 28
CONTENT_FORMAT_OCTET_STREAM = 42

BLOCK_SIZES = (16, 32, 64, 128, 256, 512, 1024)


class CoapError(Exception):
    def __init__(self, code: int):
        self.code = code


def code_str(code: int) -> str:
    return f"{code >> 5}.{code & 0x1F:02d}"


def parse_options(data: bytes, offset: int) -> tuple[list[tuple[int, bytes]], bytes]:
    """Parse the options and payload that follow the header and token"""
    options = []
    number = 0
    while offset < len(data):
        if data[offset] == 0xFF:
            return options, data[offset + 1 :]
        delta, length = data[offset] >> 4, data[offset] & 0xF
        offset += 1
        ext = []
        for nibble in (delta, length):
            if nibble == 13:
                ext.append(data[offset] + 13)
                offset += 1
            elif nibble == 14:
                ext.append(struct.unpack_from("!H", data, offset)[0] + 269)
                offset += 2
            elif nibble == 15:
                raise CoapError(CODE_BAD_REQUEST)
            else:
                ext.append(nibble)
        number += ext[0]
        value = data[offset : offset + ext[1]]
        if len(value) != ext[1]:
            raise CoapError(CODE_BAD_REQUEST)
        offset += ext[1]
        options.append((number, value))
    return options, b""


def encode_options(options: list[tuple[int, bytes]]) -> bytes:
    """Encode options, which must be sorted by option number"""
    out = bytearray()
    previous = 0
    for number, value in options:
        header = bytearray(1)
        nibbles = []
        for field in (number - previous, len(value)):
            if field < 13:
                nibbles.append(field)
            elif field < 269:
                nibbles.append(13)
                header.append(field - 13)
            else:
                nibbles.append(14)
                header += struct.pack("!H", field - 269)
        # Extended delta bytes precede extended length bytes, matching the order appended above
        header[0] = (nibbles[0] << 4) | nibbles[1]
        out += header + value
        previous = number
    return bytes(out)


def encode_uint(value: int) -> bytes:
    """Encode an unsigned integer option value in the minimum number of bytes"""
    return value.to_bytes((value.bit_length() + 7) // 8, "big")


def import_dtls_psk() -> types.ModuleType:
    """Import the DTLS server next to this file

    Custom tools are not imported as a package, so the module is loaded from its path.
    """
    path = pathlib.Path(__file__).resolve().parent / "dtls_psk.py"
    spec = importlib.util.spec_from_file_location("dtls_psk", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Failed to import {path}")
    module = importlib.util.module_from_spec(spec)
    # dataclasses requires the module to be registered while it is executed
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class DeviceKeys:
    """CoAP DTLS PSKs of the devices seen by `gateway_udp`

    Devices derive the PSK from their device key, the X25519 shared secret between the
    device key pair and the cloud key pair. The device public key is queried with the
    `security_state` RPC when a device is first seen and after it reboots. The RPC server
    on a device runs one command at a time, so the key must be known before the device
    starts a download with `coap_download`.
    """

    # Salt and info of the PSK derivation (`coap_dtls_load` in infuse-sdk)
    PSK_SALT = struct.pack("<H", 0x7856)
    PSK_INFO = b"coap"
    RPC_TIMEOUT_S = 5.0
    RETRY_S = 10.0

    def __init__(self, cloud_key: pathlib.Path, gateway_port: int):
        with cloud_key.open("rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
        if not isinstance(key, x25519.X25519PrivateKey):
            raise ValueError(f"{cloud_key} is not an X25519 private key")
        self._cloud_key = key
        self._cloud_public = key.public_key().public_bytes_raw()
        self._decoder = TDF()
        self._lock = threading.Lock()
        self._psks: dict[int, bytes] = {}
        self._uptime: dict[int, int] = {}
        # Earliest time to query each device that has no valid key
        self._query_at: dict[int, float] = {}
        self._queued: set[int] = set()
        self._queue: queue.Queue[int] = queue.Queue()
        self._stop = threading.Event()
        self._mux = LocalClientMux(default_multicast_address(gateway_port))
        self._notifications = self._mux.channel(rx_timeout=0.5, max_queued=10000)
        self._rpc = self._mux.channel(rx_timeout=0.5)
        self._threads = [
            threading.Thread(target=self._listen, name="keys-listen", daemon=True),
            threading.Thread(target=self._query, name="keys-query", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    @staticmethod
    def _log(msg: str):
        print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)

    def psk(self, identity: bytes) -> bytes | None:
        """PSK of a DTLS identity (the device ID as 16 hex characters)"""
        try:
            infuse_id = int(identity.decode("ascii"), 16)
        except ValueError:
            return None
        with self._lock:
            psk = self._psks.get(infuse_id)
        if psk is None:
            self._log(f"No key for {infuse_id:016x} yet, querying")
            self._request(infuse_id, force=True)
        return psk

    def invalidate(self, identity: bytes):
        """The PSK of a device failed, it may have been replaced"""
        try:
            infuse_id = int(identity.decode("ascii"), 16)
        except ValueError:
            return
        with self._lock:
            had_key = self._psks.pop(infuse_id, None) is not None
        if had_key:
            self._log(f"Key for {infuse_id:016x} rejected, querying again")
            self._request(infuse_id, force=True)

    def _request(self, infuse_id: int, force: bool = False):
        with self._lock:
            if infuse_id in self._queued:
                return
            if not force and time.monotonic() < self._query_at.get(infuse_id, 0.0):
                return
            self._queued.add(infuse_id)
        self._queue.put(infuse_id)

    def _listen(self):
        while not self._stop.is_set():
            try:
                notification = self._notifications.receive()
            except (ValueError, KeyError, OSError):
                time.sleep(0.1)
                continue
            if not isinstance(notification, ClientNotificationEpacketReceived):
                continue
            epacket = notification.epacket
            infuse_id = epacket.route[0].infuse_id
            rebooted = False
            if epacket.ptype == InfuseType.TDF:
                rebooted = self._observe_uptime(infuse_id, epacket.payload)
            with self._lock:
                if rebooted:
                    # New boot, the device key may have changed (always on native_sim)
                    self._psks.pop(infuse_id, None)
                    self._query_at.pop(infuse_id, None)
                known = infuse_id in self._psks
            if not known:
                self._request(infuse_id)

    def _observe_uptime(self, infuse_id: int, payload: bytes) -> bool:
        """Returns whether the device rebooted, from the uptime in announcements"""
        try:
            for reading in self._decoder.decode(payload):
                data = reading.data[-1]
                if isinstance(data, (readings.announce, readings.announce_v2)):
                    previous = self._uptime.get(infuse_id)
                    self._uptime[infuse_id] = data.uptime
                    return previous is not None and data.uptime < previous
        except (ValueError, KeyError, IndexError, struct.error):
            pass
        return False

    def _query(self):
        while not self._stop.is_set():
            try:
                infuse_id = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            psk, error = self._query_psk(infuse_id)
            with self._lock:
                self._queued.discard(infuse_id)
                if psk is not None:
                    self._psks[infuse_id] = psk
                    self._query_at.pop(infuse_id, None)
                else:
                    self._query_at[infuse_id] = time.monotonic() + self.RETRY_S
            if psk is not None:
                self._log(f"Key for {infuse_id:016x} ready")
            else:
                self._log(f"Key for {infuse_id:016x} unavailable: {error}")

    def _query_psk(self, infuse_id: int) -> tuple[bytes | None, str]:
        try:
            with self._rpc.connection(
                infuse_id,
                GatewayRequestConnectionRequest.DataType.COMMAND,
                int(1000 * self.RPC_TIMEOUT_S),
            ) as max_payload:
                rpc_client = RpcClient(self._rpc, max_payload, infuse_id)
                rpc_client.set_timeout(self.RPC_TIMEOUT_S)
                header, response = rpc_client.run_standard_cmd(
                    security_state.COMMAND_ID,
                    Auth.NETWORK,
                    random.randbytes(16),
                    security_state.response.vla_from_buffer_copy,
                )
        except (OSError, ConnectionError, TimeoutError, ValueError, RuntimeError) as e:
            return None, f"security_state failed ({e or type(e).__name__})"
        if header is None or response is None:
            return None, "security_state timed out"
        if header.return_code != 0:
            return None, f"security_state returned {header.return_code}"
        if bytes(response.cloud_public_key) != self._cloud_public:
            return None, "device uses a different cloud key"
        device_public = x25519.X25519PublicKey.from_public_bytes(
            bytes(response.device_public_key)
        )
        shared = self._cloud_key.exchange(device_public)
        return hkdf_derive(shared, self.PSK_SALT, self.PSK_INFO), ""

    def close(self):
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._notifications.close()
        self._rpc.close()
        self._mux.close()


class SubCommand(InfuseCommand):
    @classmethod
    def add_parser(cls, parser: argparse.ArgumentParser):
        parser.add_argument(
            "directory", type=ValidDir, help="Directory to serve files from"
        )
        parser.add_argument(
            "--host", type=str, default="0.0.0.0", help="Address to listen on"
        )
        parser.add_argument(
            "--port",
            type=int,
            help="UDP port to listen on (default 5683, or 5684 with --key)",
        )
        parser.add_argument(
            "--block-size",
            type=int,
            default=1024,
            choices=BLOCK_SIZES,
            help="Largest block size to serve, smaller sizes requested by clients are respected",
        )
        parser.add_argument(
            "--quiet", action="store_true", help="Don't print served files"
        )
        parser.add_argument(
            "--key",
            type=ValidFile,
            help="Cloud private key (X25519 PEM) of the devices. Serve over DTLS, with the PSK "
            "derived from each device key, instead of plain UDP",
        )
        parser.add_argument(
            "--gateway-port",
            type=int,
            default=8751,
            help="gateway_udp local client port, to query device keys (with --key)",
        )

    def __init__(self, args: argparse.Namespace):
        super().__init__(args)
        self._args = args
        self._root = pathlib.Path(args.directory).resolve()
        self._max_szx = BLOCK_SIZES.index(args.block_size)
        self._message_id = int(time.time()) & 0xFFFF
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        port = args.port
        if port is None:
            port = 5684 if args.key is not None else 5683
        self._sock.bind((args.host, port))
        self._keys: DeviceKeys | None = None
        self._dtls = None
        if args.key is not None:
            dtls_psk = import_dtls_psk()
            self._keys = DeviceKeys(pathlib.Path(args.key), args.gateway_port)
            self._dtls = dtls_psk.DtlsPskServer(
                send=lambda peer, datagram: self._sock.sendto(datagram, peer),
                psk_lookup=self._keys.psk,
                on_data=self._handle_dtls,
                on_failure=self._dtls_failure,
            )

    def _log(self, msg: str):
        if not self._args.quiet:
            print(f"{time.strftime('%H:%M:%S')} {msg}")

    def _resolve(self, options: list[tuple[int, bytes]]) -> pathlib.Path:
        segments = [
            value.decode("utf-8", errors="replace")
            for number, value in options
            if number == OPTION_URI_PATH
        ]
        if not segments or any(
            s in ("", ".", "..") or "/" in s or "\\" in s for s in segments
        ):
            raise CoapError(CODE_NOT_FOUND)
        path = self._root.joinpath(*segments).resolve()
        # Reject anything that escapes the served directory (e.g. through symlinks)
        if not path.is_relative_to(self._root) or not path.is_file():
            raise CoapError(CODE_NOT_FOUND)
        return path

    def _handle_get(
        self, options: list[tuple[int, bytes]], addr
    ) -> tuple[int, list[tuple[int, bytes]], bytes]:
        path = self._resolve(options)
        size = path.stat().st_size

        block2 = [value for number, value in options if number == OPTION_BLOCK2]
        if block2:
            raw = int.from_bytes(block2[0], "big")
            num, szx = raw >> 4, raw & 0x7
            if szx == 7:
                raise CoapError(CODE_BAD_OPTION)
            szx = min(szx, self._max_szx)
            # Blocks are requested in units of the client's size, convert if we reduced it
            num = (num * BLOCK_SIZES[raw & 0x7]) // BLOCK_SIZES[szx]
        else:
            num, szx = 0, self._max_szx
        block_size = BLOCK_SIZES[szx]

        offset = num * block_size
        if offset > size or (offset == size and size != 0):
            raise CoapError(CODE_BAD_OPTION)
        with path.open("rb") as f:
            f.seek(offset)
            payload = f.read(block_size)
        more = offset + len(payload) < size

        response_options = [
            (OPTION_CONTENT_FORMAT, encode_uint(CONTENT_FORMAT_OCTET_STREAM))
        ]
        if block2 or more:
            response_options.append(
                (OPTION_BLOCK2, encode_uint((num << 4) | (int(more) << 3) | szx))
            )
        if num == 0:
            response_options.append((OPTION_SIZE2, encode_uint(size)))
            name = path.relative_to(self._root).as_posix()
            self._log(
                f"{addr[0]}:{addr[1]} GET {name} ({size} bytes, {block_size} byte blocks)"
            )
        elif not more:
            self._log(
                f"{addr[0]}:{addr[1]} completed {path.relative_to(self._root).as_posix()}"
            )
        return CODE_CONTENT, response_options, payload

    def _handle(self, data: bytes, addr) -> bytes | None:
        if len(data) < 4:
            return None
        version, msg_type, tkl = data[0] >> 6, (data[0] >> 4) & 0x3, data[0] & 0xF
        code, message_id = data[1], struct.unpack_from("!H", data, 2)[0]
        if version != COAP_VERSION or tkl > 8 or len(data) < 4 + tkl:
            return None
        token = data[4 : 4 + tkl]

        if msg_type in (TYPE_ACK, TYPE_RST):
            # ACKs of our (non-confirmable) responses, nothing to do
            return None
        if code == CODE_EMPTY:
            # CoAP ping, respond with a reset
            return struct.pack(
                "!BBH", (COAP_VERSION << 6) | (TYPE_RST << 4), CODE_EMPTY, message_id
            )
        if code >> 5 != 0:
            # Not a request
            return None

        try:
            try:
                options, _ = parse_options(data, 4 + tkl)
            except (IndexError, struct.error) as e:
                # Extended option delta or length truncated by the end of the message
                raise CoapError(CODE_BAD_REQUEST) from e
            if code != CODE_GET:
                raise CoapError(CODE_METHOD_NOT_ALLOWED)
            rsp_code, rsp_options, payload = self._handle_get(options, addr)
        except CoapError as e:
            rsp_code, rsp_options, payload = e.code, [], b""
            self._log(f"{addr[0]}:{addr[1]} request failed with {code_str(e.code)}")

        if msg_type == TYPE_CON:
            # Piggybacked response in the ACK
            rsp_type, rsp_id = TYPE_ACK, message_id
        else:
            rsp_type = TYPE_NON
            self._message_id = (self._message_id + 1) & 0xFFFF
            rsp_id = self._message_id

        header = struct.pack(
            "!BBH", (COAP_VERSION << 6) | (rsp_type << 4) | len(token), rsp_code, rsp_id
        )
        return (
            header
            + token
            + encode_options(rsp_options)
            + (b"\xff" + payload if payload else b"")
        )

    def _handle_dtls(self, session, data: bytes):
        response = self._handle(data, session.peer)
        if response is not None:
            session.send(response)

    def _dtls_failure(self, addr, identity: bytes, error: str):
        self._log(f"{addr[0]}:{addr[1]} DTLS failure: {error}")
        if identity and self._keys is not None:
            self._keys.invalidate(identity)

    def run(self):
        host, port = self._sock.getsockname()
        mode = "DTLS" if self._dtls is not None else "UDP"
        print(f"CoAP server serving '{self._root}' on {host}:{port} ({mode})")
        while True:
            try:
                data, addr = self._sock.recvfrom(2048)
            except ConnectionResetError:
                # Windows reports ICMP port unreachable from previous sends here
                continue
            # Empty CoAP messages (pings) are answered without DTLS, as liveness probes
            if self._dtls is not None and len(data) != 4:
                try:
                    self._dtls.handle(data, addr)
                except (ValueError, IndexError, struct.error) as e:
                    self._log(f"{addr[0]}:{addr[1]} malformed DTLS datagram ({e})")
                continue
            response = self._handle(data, addr)
            if response is not None:
                self._sock.sendto(response, addr)

    def close(self):
        if self._keys is not None:
            self._keys.close()
        self._sock.close()
