#!/usr/bin/env python3

"""Boot, monitor and control the services required by the porcupine demo"""

import argparse
import asyncio
import base64
import binascii
import collections
import concurrent.futures
import ctypes
import dataclasses
import errno
import functools
import hmac
import html
import ipaddress
import importlib.util
import itertools
import math
import os
import pathlib
import random
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable
from typing import Any

import yaml
from aiohttp import web

import infuse_iot.definitions.rpc as rpc_defs
from infuse_iot.commands import InfuseCommand
from infuse_iot.common import InfuseType
from infuse_iot.epacket.packet import Auth
from infuse_iot.generated.rpc_errors import RPCError
from infuse_iot.generated.tdf_definitions import readings
from infuse_iot.rpc_client import RpcClient
from infuse_iot.socket_comms import (
    ClientNotificationCommsCheck,
    ClientNotificationEpacketReceived,
    GatewayRequestCommsCheck,
    GatewayRequestConnectionRequest,
    LocalClientChannel,
    LocalClientMux,
    default_multicast_address,
)
from infuse_iot.tdf import TDF
from infuse_iot.time import InfuseTime
from infuse_iot.util.argparse import ValidFile
from infuse_iot.zephyr.net import AddressFamily, SockType

# Only present in python-tools definitions generated after WIFI_STATUS was added
WIFI_STATUS = getattr(readings, "wifi_status", None)

ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# Copy of the infuse-sdk `led_grid` layout handling, next to this file
LED_LAYOUT_PATH = pathlib.Path(__file__).resolve().parent / "led_layout.py"


class ConfigError(Exception):
    pass


def import_led_layout() -> types.ModuleType:
    """Import the layout handling shared with `led_grid.py`

    Custom tools are not imported as a package, so the module is loaded from its path.
    """
    if not LED_LAYOUT_PATH.exists():
        raise ConfigError(f"Layout support not found at {LED_LAYOUT_PATH}")
    spec = importlib.util.spec_from_file_location("led_layout", LED_LAYOUT_PATH)
    if spec is None or spec.loader is None:
        raise ConfigError(f"Failed to import {LED_LAYOUT_PATH}")
    module = importlib.util.module_from_spec(spec)
    # dataclasses requires the module to be registered while it is executed
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Service:
    """A supervised child process with an application-level liveness probe"""

    PROBE_INTERVAL_S = 2.0
    # Probe results older than this are considered stale
    LIVENESS_TIMEOUT_S = 3 * PROBE_INTERVAL_S + 1.0
    # Time allowed after starting before a missing probe response is reported
    STARTUP_GRACE_S = 10.0
    # Runtime after which a process exiting is not considered part of a crash loop
    STABLE_RUNTIME_S = 60.0
    MAX_RESTART_DELAY_S = 30.0

    def __init__(self, name: str, argv: list[str], cwd: pathlib.Path, restart: bool):
        self.name = name
        self.argv = argv
        self.cwd = cwd
        self.restart = restart
        self.probe: Callable[[], bool] | None = None
        self.details: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._started_at: float | None = None
        self._next_start = 0.0
        self._last_ok: float | None = None
        self._last_line = ""
        self._restarts = 0
        self._crash_count = 0
        self._exit_code: int | None = None

    def mark_ok(self):
        with self._lock:
            self._last_ok = time.monotonic()

    def _start(self):
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        # Separate process groups so that a terminal Ctrl+C only reaches the controller, which
        # stops the services itself (rather than racing the supervisor restarting them)
        if sys.platform == "win32":
            kwargs: dict[str, Any] = {
                "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
            }
        else:
            kwargs = {"start_new_session": True}
        print(f"[controller] starting {self.name}: {' '.join(self.argv)}")
        try:
            proc = subprocess.Popen(
                self.argv,
                cwd=self.cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **kwargs,
            )
        except OSError as e:
            with self._lock:
                self._last_line = f"Failed to start: {e}"
                self._schedule_restart(time.monotonic(), ran_for=0.0)
            return
        with self._lock:
            self._proc = proc
            self._started_at = time.monotonic()
            self._last_ok = None
            self._exit_code = None
        threading.Thread(
            target=self._read_output,
            args=(proc,),
            daemon=True,
            name=f"{self.name}-output",
        ).start()

    def _read_output(self, proc: subprocess.Popen):
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            print(f"[{self.name}] {line}", flush=True)
            if stripped := ANSI_ESCAPE.sub("", line).strip():
                with self._lock:
                    self._last_line = stripped

    def _schedule_restart(self, now: float, ran_for: float):
        if ran_for >= self.STABLE_RUNTIME_S:
            self._crash_count = 0
        self._crash_count += 1
        delay = min(self.MAX_RESTART_DELAY_S, 2.0 ** (self._crash_count - 1))
        self._next_start = now + delay

    def supervise(self, stopping: bool):
        """Start the process if required, and detect exits"""
        now = time.monotonic()
        with self._lock:
            proc = self._proc
            if proc is not None and (code := proc.poll()) is not None:
                ran_for = now - (self._started_at or now)
                self._proc = None
                self._exit_code = code
                if self.restart and not stopping:
                    self._schedule_restart(now, ran_for)
                    print(
                        f"[controller] {self.name} exited ({code}), restarting in {self._next_start - now:.0f}s"
                    )
                else:
                    print(f"[controller] {self.name} exited ({code})")
                return
            should_start = (
                proc is None
                and not stopping
                and now >= self._next_start
                and (self._exit_code is None or self.restart)
            )
            if should_start and self._exit_code is not None:
                self._restarts += 1
        if should_start:
            self._start()

    def run_probe(self):
        if self.probe is None:
            return
        with self._lock:
            running = self._proc is not None
        if running and self.probe():
            self.mark_ok()

    def stop(self, timeout: float = 3.0, kill: bool = False):
        with self._lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        if kill:
            proc.kill()
            proc.wait()
            return
        if sys.platform == "win32":
            proc.terminate()
        else:
            # Allow the tool to clean up as if Ctrl+C was pressed
            proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def status(self) -> dict:
        now = time.monotonic()
        with self._lock:
            status: dict[str, Any] = {
                "name": self.name,
                "command": " ".join(self.argv),
                "restarts": self._restarts,
                "last_output": self._last_line,
                "uptime_s": None,
                "last_ok_age_s": None
                if self._last_ok is None
                else round(now - self._last_ok, 1),
                "details": dict(self.details),
            }
            if self._proc is not None:
                assert self._started_at is not None
                status["uptime_s"] = round(now - self._started_at)
                if (
                    self._last_ok is not None
                    and now - self._last_ok < self.LIVENESS_TIMEOUT_S
                ):
                    status["state"] = "running"
                elif now - self._started_at < self.STARTUP_GRACE_S:
                    status["state"] = "starting"
                else:
                    status["state"] = "unresponsive"
            elif self._exit_code is None:
                status["state"] = "starting"
            elif self.restart:
                status["state"] = "restarting"
                status["exit_code"] = self._exit_code
                status["restart_in_s"] = max(0, round(self._next_start - now))
            else:
                status["state"] = "exited"
                status["exit_code"] = self._exit_code
        return status


def probe_address(host: str) -> str:
    return "127.0.0.1" if host in ("0.0.0.0", "") else host


def sntp_probe(address: tuple[str, int]) -> bool:
    """Query the SNTP server and validate the response"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1.0)
        tx_timestamp = struct.pack("!Q", time.time_ns() & 0xFFFFFFFFFFFFFFFF)
        try:
            sock.sendto(bytes([(4 << 3) | 3]) + bytes(39) + tx_timestamp, address)
            rsp = sock.recv(512)
        except OSError:
            return False
    return (
        len(rsp) >= 48
        and (rsp[0] & 0x7) == 4
        and rsp[1] != 0
        and rsp[24:32] == tx_timestamp
    )


def iperf_probe(address: tuple[str, int], udp: bool) -> bool:
    """Send an iperf UDP FIN for an unknown session, which is answered with empty statistics"""
    if not udp:
        # TCP only server, check that connections are accepted
        try:
            with socket.create_connection(address, timeout=1.0):
                return True
        except OSError:
            return False
    datagram_id = -1
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1.0)
        try:
            sock.sendto(struct.pack("!iIII", datagram_id, 0, 0, 0) + bytes(24), address)
            rsp = sock.recv(512)
        except OSError:
            return False
    return (
        len(rsp) >= 56
        and struct.unpack_from("!i", rsp)[0] == datagram_id
        and (rsp[16] & 0x80) != 0
    )


def coap_probe(address: tuple[str, int]) -> bool:
    """Send a CoAP ping (empty confirmable message), which should be answered with a reset"""
    message_id = int.from_bytes(os.urandom(2), "big")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1.0)
        try:
            sock.sendto(struct.pack("!BBH", 0x40, 0x00, message_id), address)
            rsp = sock.recv(512)
        except OSError:
            return False
    return (
        len(rsp) >= 4
        and (rsp[0] >> 4) == 0x7
        and struct.unpack_from("!H", rsp, 2)[0] == message_id
    )


class RouterMonitor:
    """Reachability of the HaLow router over SSH, reported alongside the services"""

    PROBE_INTERVAL_S = 10.0
    LIVENESS_TIMEOUT_S = 2 * PROBE_INTERVAL_S + 5.0
    # SSH connection timeout, and limit on each complete command
    CONNECT_TIMEOUT_S = 5
    COMMAND_TIMEOUT_S = 10.0
    # Alert IEs are removed from the beacons after this long, so that devices that boot later
    # (which alert on the first IE they receive) are not alerted
    ALERT_CLEAR_S = 10.0

    def __init__(self, address: str, user: str, port: int, oui: int):
        self.destination = f"{user}@{address}"
        # Never prompt for passwords or host keys, as there is no terminal to answer them
        self.argv = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={self.CONNECT_TIMEOUT_S}",
            "-p",
            str(port),
            self.destination,
        ]
        self._lock = threading.Lock()
        self._probed = False
        self._last_ok: float | None = None
        self._last_line = ""
        self._oui = oui
        # Serialises changes to the beacon IEs
        self._alert_lock = threading.Lock()
        self._alert_counter = 0
        self._alert_active = False
        self._clear_timer: threading.Timer | None = None

    def _ssh(self, command: str) -> tuple[bool, str]:
        """Run a command on the router, returning success and the last line of output"""
        try:
            result = subprocess.run(
                [*self.argv, command],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.COMMAND_TIMEOUT_S,
            )
        except FileNotFoundError:
            return False, "ssh client not found"
        except subprocess.TimeoutExpired:
            return False, "SSH command timed out"
        ok = result.returncode == 0
        # SSH warnings are printed on stderr even when the command succeeds
        output = result.stdout if ok else result.stderr or result.stdout
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        return ok, lines[-1] if lines else ""

    def alert(self) -> tuple[bool, str]:
        """Add a new alert IE to the router beacons, which devices display on their LEDs"""
        with self._alert_lock:
            if self._clear_timer is not None:
                self._clear_timer.cancel()
            # Devices only alert when the payload changes, so it must differ from every previous
            # alert, including those sent before the controller was restarted
            self._alert_counter = max(self._alert_counter + 1, int(time.time()))
            self._alert_counter &= 0xFFFFFFFF
            ie = f"{self._oui:06X}{self._alert_counter:08X}"
            # Adding an IE does not replace existing ones, and devices only use the first
            ok, line = self._ssh(
                f"morse_cli vendor_ie -c -b && morse_cli vendor_ie -a {ie} -b"
            )
            self._alert_active = True
            if ok:
                self._clear_timer = threading.Timer(
                    self.ALERT_CLEAR_S, self._clear_alert, args=(self._alert_counter,)
                )
                self._clear_timer.daemon = True
                self._clear_timer.start()
        print(f"[controller] alert {ie}: {'sent' if ok else 'failed'} {line}".rstrip())
        return ok, line

    def _clear_alert(self, counter: int | None = None):
        with self._alert_lock:
            # A newer alert has been sent since this clear was scheduled
            if counter is not None and counter != self._alert_counter:
                return
            if not self._alert_active:
                return
            ok, line = self._ssh("morse_cli vendor_ie -c -b")
            if ok:
                self._alert_active = False
            else:
                print(f"[controller] failed to clear alert: {line}")

    def close(self):
        """Remove any alert from the beacons"""
        with self._alert_lock:
            if self._clear_timer is not None:
                self._clear_timer.cancel()
        self._clear_alert()

    def run(self, stop: threading.Event):
        while True:
            ok, line = self._ssh("uptime")
            with self._lock:
                self._probed = True
                if ok:
                    self._last_ok = time.monotonic()
                self._last_line = line
            if stop.wait(self.PROBE_INTERVAL_S):
                return

    def status(self) -> dict:
        now = time.monotonic()
        with self._lock:
            age = None if self._last_ok is None else now - self._last_ok
            if not self._probed:
                state = "starting"
            elif age is not None and age < self.LIVENESS_TIMEOUT_S:
                state = "running"
            else:
                state = "unresponsive"
            return {
                "name": "halow_router",
                "command": " ".join(self.argv),
                "state": state,
                "restarts": 0,
                "last_output": self._last_line,
                "uptime_s": None,
                "last_ok_age_s": None if age is None else round(age, 1),
                "details": {"ssh": self.destination},
            }


@dataclasses.dataclass
class DeviceState:
    """Latest activity, announced firmware and SoC temperature of a device"""

    last_rx: float
    announced: float | None = None
    application: int | None = None
    version: str | None = None
    git_hash: str | None = None
    uptime_s: int | None = None
    reboots: int | None = None
    # Boots observed by the controller: the reboot count alone misses boots of devices
    # without persistent storage (native_sim), so uptime going backwards also counts
    boots: int = 0
    soc_temperature_c: float | None = None
    soc_temperature_time: float | None = None
    mac: str | None = None
    wifi_bssid: str | None = None
    wifi_band: int | None = None
    wifi_channel: int | None = None
    wifi_rssi: int | None = None
    wifi_time: float | None = None
    # Earliest time to (re)query the MAC address
    mac_next_query: float = 0.0

    def to_json(self, now: float) -> dict[str, Any]:
        return {
            "last_rx_age_s": round(now - self.last_rx, 1),
            "announce_age_s": None
            if self.announced is None
            else round(now - self.announced, 1),
            "application": None
            if self.application is None
            else f"0x{self.application:08x}",
            "version": self.version,
            "git_hash": self.git_hash,
            "uptime_s": self.uptime_s,
            "reboots": self.reboots,
            "boots": self.boots,
            "soc_temperature_c": None
            if self.soc_temperature_c is None
            else round(self.soc_temperature_c, 2),
            "mac": self.mac,
            "wifi": None
            if self.wifi_time is None
            else {
                "bssid": self.wifi_bssid,
                "band": self.wifi_band,
                "channel": self.wifi_channel,
                "rssi_dbm": self.wifi_rssi,
                "age_s": round(now - self.wifi_time, 1),
            },
            "soc_temperature_age_s": None
            if self.soc_temperature_time is None
            else round(now - self.soc_temperature_time, 1),
        }


class GatewayMonitor:
    """Liveness and activity of `gateway_udp`, from its local client notifications"""

    DEVICE_ACTIVE_S = 30.0
    # Distinct build colours on the status page. Adjacent grid cells can have any pair of
    # colours, and only three hues stay distinguishable in every pairing (including for
    # colour vision deficiencies). Additional builds are shown in a neutral colour.
    BUILD_COLOURS = 3
    # KV key holding the WiFi interface MAC address (KV_KEY_WIFI_MAC)
    KV_KEY_WIFI_MAC = 23
    MAC_QUERY_TIMEOUT_S = 5.0
    # Retry delay after a failed query, and after a device reported no MAC address
    MAC_RETRY_S = 30.0
    MAC_MISSING_RETRY_S = 300.0

    def __init__(self, service: Service, server_port: int, layout: Any):
        self._service = service
        self._layout = layout
        # A single socket for the controller, shared by the listener and every RPC
        self.mux = LocalClientMux(default_multicast_address(server_port))
        # The listener is the only consumer that sees every notification, so it queues more
        self._client = self.mux.channel(rx_timeout=0.5, max_queued=10000)
        self._rpc_client = self.mux.channel(rx_timeout=0.5)
        self._lock = threading.Lock()
        self._devices: dict[int, DeviceState] = {}
        self._packets = 0
        self._decoder = TDF()
        # Colour slot of each firmware build (git hash). Builds keep their slot after no device
        # reports them, so that updated devices change colour, until the slot is needed.
        self._build_slots: dict[str, int] = {}
        # When each build was last reported, to give up the slot unused for longest first
        self._build_seen: dict[str, float] = {}
        service.probe = self._probe

    def _probe(self) -> bool:
        # The response arrives as a notification, which marks the service as alive
        try:
            self._client.send(GatewayRequestCommsCheck())
        except OSError:
            # ICMP port unreachable from an earlier request while the gateway was down
            pass
        return False

    def listen(self, stop: threading.Event):
        while not stop.is_set():
            try:
                notification = self._client.receive()
            except (ValueError, KeyError, OSError):
                # Malformed notification or transient socket error
                time.sleep(0.1)
                continue
            if isinstance(notification, ClientNotificationCommsCheck):
                self._service.mark_ok()
            elif isinstance(notification, ClientNotificationEpacketReceived):
                # Any traffic also proves the gateway is alive
                self._service.mark_ok()
                self._handle_packet(notification)
            self._update_details()

    def _handle_packet(self, notification: ClientNotificationEpacketReceived):
        now = time.monotonic()
        epacket = notification.epacket
        announce = None
        soc_temperature = None
        wifi_network = None
        if epacket.ptype == InfuseType.TDF:
            try:
                for reading in self._decoder.decode(epacket.payload):
                    # Only the most recent sample of each reading is of interest
                    data = reading.data[-1]
                    if isinstance(data, (readings.announce, readings.announce_v2)):
                        announce = data
                    elif isinstance(data, readings.soc_temperature):
                        soc_temperature = data.temperature
                    elif WIFI_STATUS is not None and isinstance(data, WIFI_STATUS):
                        wifi_network = data.network
            except (ValueError, KeyError, IndexError, struct.error):
                # Undecodable TDFs don't affect device activity
                pass

        with self._lock:
            self._packets += 1
            infuse_id = epacket.route[0].infuse_id
            device = self._devices.setdefault(infuse_id, DeviceState(last_rx=now))
            device.last_rx = now
            if announce is not None:
                v = announce.version
                device.announced = now
                device.application = announce.application
                # Infuse-IoT applications report the short git hash as the build number
                device.version = f"{v.major}.{v.minor}.{v.revision}"
                device.git_hash = f"{v.build_num:08x}"
                if device.uptime_s is not None and (
                    announce.uptime < device.uptime_s
                    or announce.reboots != device.reboots
                ):
                    device.boots += 1
                device.uptime_s = announce.uptime
                device.reboots = announce.reboots
            if soc_temperature is not None:
                device.soc_temperature_c = soc_temperature
                device.soc_temperature_time = now
            if wifi_network is not None:
                # Only logged while connected, so the values are always meaningful
                device.wifi_bssid = ":".join(
                    f"{b:02x}" for b in wifi_network.bssid.to_bytes(6, "big")
                )
                device.wifi_band = wifi_network.band
                device.wifi_channel = wifi_network.channel
                device.wifi_rssi = wifi_network.rssi
                device.wifi_time = now

    def _update_details(self):
        now = time.monotonic()
        with self._lock:
            active = sum(
                1
                for i, d in self._devices.items()
                if i in self._layout and now - d.last_rx < self.DEVICE_ACTIVE_S
            )
            unknown = sum(1 for i in self._devices if i not in self._layout)
            last_rx = min(
                (now - d.last_rx for d in self._devices.values()), default=None
            )
            self._service.details = {
                "devices_active": active,
                "devices_total": len(self._layout),
                "unknown_devices": unknown,
                "packets": self._packets,
                "last_rx_age_s": None if last_rx is None else round(last_rx, 1),
            }

    def _assign_build_colours(self, now: float) -> dict[str, int | None]:
        """Colour slot of each reported build, stable while any device reports it

        Builds that no device reports keep their slot until a new build needs it, so that a
        device updated to another build changes colour (rather than the new build taking the
        slot that the previous build just freed).
        """
        present = {d.git_hash for d in self._devices.values() if d.git_hash is not None}
        for git_hash in present:
            self._build_seen[git_hash] = now
        for git_hash in sorted(present - self._build_slots.keys()):
            free = sorted(
                set(range(self.BUILD_COLOURS)) - set(self._build_slots.values())
            )
            if not free:
                absent = [h for h in self._build_slots if h not in present]
                if not absent:
                    # Every slot is in use, further builds are neutral
                    break
                oldest = min(absent, key=self._build_seen.__getitem__)
                free = [self._build_slots.pop(oldest)]
                del self._build_seen[oldest]
            self._build_slots[git_hash] = free[0]
        return {h: self._build_slots.get(h) for h in present}

    def device_states(self) -> tuple[dict[int, dict[str, Any]], dict[str, int | None]]:
        """Activity and firmware of each device that has been seen, and build colours"""
        now = time.monotonic()
        with self._lock:
            build_slots = self._assign_build_colours(now)
            states = {i: d.to_json(now) for i, d in self._devices.items()}
            return states, build_slots

    def _next_mac_query(self) -> int | None:
        """Active device without a known MAC address that is due for a query"""
        now = time.monotonic()
        with self._lock:
            for infuse_id, device in self._devices.items():
                if (
                    device.mac is None
                    and now >= device.mac_next_query
                    and now - device.last_rx < self.DEVICE_ACTIVE_S
                ):
                    return infuse_id
        return None

    def _query_mac(self, infuse_id: int) -> tuple[str | None, float]:
        """Read the MAC address from the device KV store, returns the retry delay"""
        request = bytes(rpc_defs.kv_read.request(1)) + bytes(
            (ctypes.c_uint16 * 1)(self.KV_KEY_WIFI_MAC)
        )
        try:
            with self._rpc_client.connection(
                infuse_id,
                GatewayRequestConnectionRequest.DataType.COMMAND,
                int(1000 * self.MAC_QUERY_TIMEOUT_S),
            ) as max_payload:
                client = RpcClient(self._rpc_client, max_payload, infuse_id)
                client.set_timeout(self.MAC_QUERY_TIMEOUT_S)
                header, response = client.run_standard_cmd(
                    rpc_defs.kv_read.COMMAND_ID,
                    Auth.DEVICE,
                    request,
                    rpc_defs.kv_read.response.vla_from_buffer_copy,
                )
        except (OSError, ConnectionError, TimeoutError, ValueError, RuntimeError):
            return None, self.MAC_RETRY_S
        if header is None or header.return_code != 0 or response is None:
            return None, self.MAC_RETRY_S
        for value in response.values:
            if value.id == self.KV_KEY_WIFI_MAC and value.len == 6:
                return ":".join(f"{b:02x}" for b in bytes(value.data)), 0.0
        # Key not present (e.g. no WiFi interface)
        return None, self.MAC_MISSING_RETRY_S

    def resolve_macs(self, stop: threading.Event):
        """Query the MAC address of each device, one at a time"""
        while not stop.wait(1.0):
            while (
                not stop.is_set() and (infuse_id := self._next_mac_query()) is not None
            ):
                mac, retry_s = self._query_mac(infuse_id)
                with self._lock:
                    device = self._devices[infuse_id]
                    device.mac = mac
                    device.mac_next_query = time.monotonic() + retry_s
                if mac is None:
                    continue
                print(f"[controller] device {infuse_id:#x} MAC address {mac}")
                # Layout entries given by MAC address take the device ID once it is known
                if (cell := self._layout.bind(mac, infuse_id)) is not None:
                    print(
                        f"[controller] device {infuse_id:#x} is at ({cell.x}, {cell.y}) "
                        f"in the layout"
                    )

    def close(self):
        self._client.close()
        self._rpc_client.close()
        self.mux.close()


def run_rpc(
    client: LocalClientChannel,
    infuse_id: int,
    cmd_cls: Any,
    params: bytes,
    timeout: float,
) -> tuple[int | None, Any]:
    """Run a command on a device, returns the RPC return code and response

    The return code is None if the command could not be run.
    """
    decode = getattr(
        cmd_cls.response, "vla_from_buffer_copy", cmd_cls.response.from_buffer_copy
    )
    try:
        with client.connection(
            infuse_id,
            GatewayRequestConnectionRequest.DataType.COMMAND,
            int(1000 * timeout),
        ) as max_payload:
            rpc_client = RpcClient(client, max_payload, infuse_id)
            rpc_client.set_timeout(timeout)
            header, response = rpc_client.run_standard_cmd(
                cmd_cls.COMMAND_ID, Auth.DEVICE, params, decode
            )
    except (OSError, ConnectionError, TimeoutError, ValueError, RuntimeError):
        return None, None
    if header is None:
        return None, None
    return header.return_code, response


class DeviceCommander:
    """Run RPCs on devices through the gateway from a pool of worker threads"""

    def __init__(self, mux: LocalClientMux, workers: int, rpc_timeout: float):
        self._mux = mux
        self._rpc_timeout = rpc_timeout
        self._local = threading.local()
        self._clients: list[LocalClientChannel] = []
        self._lock = threading.Lock()
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)

    def _client(self) -> LocalClientChannel:
        # Each worker has its own channel, as responses are filtered by the request ID
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._mux.channel(rx_timeout=1.0)
            self._local.client = client
            with self._lock:
                self._clients.append(client)
        return client

    def run(
        self, infuse_id: int, cmd_cls: Any, params: bytes, timeout: float | None = None
    ) -> int | None:
        """Run a command on a device, returns the RPC return code or None on failure"""
        return self.call(infuse_id, cmd_cls, params, timeout)[0]

    def call(
        self, infuse_id: int, cmd_cls: Any, params: bytes, timeout: float | None = None
    ) -> tuple[int | None, Any]:
        """Run a command on a device, returns the RPC return code and response"""
        timeout = self._rpc_timeout if timeout is None else timeout
        return run_rpc(self._client(), infuse_id, cmd_cls, params, timeout)

    def submit(self, fn: Callable, *args) -> concurrent.futures.Future:
        return self._pool.submit(fn, *args)

    def close(self, wait: bool = True):
        """Cancel queued commands, and wait for those in progress unless `wait` is False"""
        self._pool.shutdown(wait=wait, cancel_futures=True)
        for client in self._clients:
            client.close()


def led_set_params(colour: bytes, start_unix: float | None = None) -> bytes:
    """`led_set` request, an empty colour turns the LED off"""
    start = 0 if start_unix is None else InfuseTime.epoch_time_from_unix(start_unix)
    return bytes(rpc_defs.led_set.request(start, 0, 0, 0, 0, 100)) + colour


def state_update_params(state: int, timeout: int) -> bytes:
    """`infuse_states_update` request, a timeout of 0 sets the state permanently"""
    return bytes(rpc_defs.infuse_states_update.request(1)) + bytes(
        rpc_defs.rpc_struct_infuse_state(state, timeout)
    )


class LifeBoard:
    """Conway's Game of Life on the cells of a layout, as in `game_of_life.py`"""

    Cell = tuple[int, int]

    def __init__(self, layout: Any, wrap: bool):
        self.cells = {(d.x, d.y) for d in layout.devices}
        self.neighbours: dict[LifeBoard.Cell, list[LifeBoard.Cell]] = {}
        for x, y in self.cells:
            near = set()
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nx, ny = x + dx, y + dy
                    if wrap:
                        nx, ny = nx % layout.cols, ny % layout.rows
                    if (nx, ny) in self.cells and (nx, ny) != (x, y):
                        near.add((nx, ny))
            self.neighbours[(x, y)] = sorted(near)

    def random(self, density: float, rng: random.Random) -> set[Cell]:
        return {c for c in sorted(self.cells) if rng.random() < density}

    def step(self, alive: set[Cell]) -> set[Cell]:
        nxt = set()
        for cell in self.cells:
            count = sum(1 for n in self.neighbours[cell] if n in alive)
            if count == 3 or (count == 2 and cell in alive):
                nxt.add(cell)
        return nxt


class PaddleGame:
    """Two player paddle and ball game, with paddles in the left and right columns

    The paddles and the served ball are shown in the configured colour. The ball changes to
    the next colour of `BALL_COLOURS` each time a paddle returns it, until the next serve.
    """

    PLAYERS = ("left", "right")
    PADDLE_HEIGHT = 3
    # Frames the ball is held at the centre before it moves after a point
    SERVE_FRAMES = 2
    # Room for the ball between the paddles, and to get past a paddle
    MIN_COLS = 4
    MIN_ROWS = PADDLE_HEIGHT + 1
    # Colours of the ball after each return, full brightness primaries and secondaries that are
    # distinct on RGB LEDs. A colour that matches the paddles is skipped.
    BALL_COLOURS = tuple(
        bytes.fromhex(c)
        for c in ("ff0000", "0000ff", "ffff00", "ff00ff", "00ffff", "00ff00", "ffffff")
    )

    def __init__(self, cols: int, rows: int, colour: bytes):
        self.cols = cols
        self.rows = rows
        self.colour = colour
        self._ball_colours = [c for c in self.BALL_COLOURS if c != colour]
        self._rng = random.Random()
        self._lock = threading.Lock()
        top = (rows - self.PADDLE_HEIGHT) // 2
        self._paddles = dict.fromkeys(self.PLAYERS, top)
        self._serve(self._rng.choice((-1, 1)))

    @classmethod
    def supported(cls, layout: Any) -> bool:
        return layout.cols >= cls.MIN_COLS and layout.rows >= cls.MIN_ROWS

    def _serve(self, dx: int):
        # Start in the middle, moving towards the given side
        self._ball = (
            (self.cols - 1) // 2 if dx > 0 else self.cols // 2,
            self._rng.randrange(self.rows),
        )
        self._velocity = (dx, self._rng.choice((-1, 1)))
        self._hold = self.SERVE_FRAMES
        self._scored = False
        # Returns since the serve, selecting the colour of the ball
        self._returns = 0

    def move(self, player: str, step: int):
        if player not in self.PLAYERS or step not in (-1, 1):
            raise ValueError("Invalid paddle move")
        with self._lock:
            top = self._paddles[player] + step
            self._paddles[player] = min(max(top, 0), self.rows - self.PADDLE_HEIGHT)

    def _bounce_wall(self, y: int, dy: int) -> int:
        return -dy if not 0 <= y + dy < self.rows else dy

    def step(self):
        """Advance the ball by one frame"""
        with self._lock:
            if self._scored:
                # Ball was shown in the goal for a frame, serve towards the player who scored
                self._serve(1 if self._ball[0] == 0 else -1)
                return
            if self._hold:
                self._hold -= 1
                return
            (x, y), (dx, dy) = self._ball, self._velocity
            dy = self._bounce_wall(y, dy)
            nx, ny = x + dx, y + dy
            if nx in (0, self.cols - 1):
                top = self._paddles["left" if nx == 0 else "right"]
                if top <= ny < top + self.PADDLE_HEIGHT:
                    # Returned, the ends of the paddle angle the ball away from the centre
                    self._returns += 1
                    dx = -dx
                    if ny == top:
                        dy = -1
                    elif ny == top + self.PADDLE_HEIGHT - 1:
                        dy = 1
                    dy = self._bounce_wall(y, dy)
                    nx, ny = x + dx, y + dy
                else:
                    self._scored = True
            self._ball = (nx, ny)
            self._velocity = (dx, dy)

    def lit(self) -> dict[tuple[int, int], bytes]:
        """Colour of each lit cell"""
        with self._lock:
            cells = {}
            for player, top in self._paddles.items():
                x = 0 if player == "left" else self.cols - 1
                cells.update(
                    ((x, top + i), self.colour) for i in range(self.PADDLE_HEIGHT)
                )
            if self._returns == 0 or not self._ball_colours:
                ball = self.colour
            else:
                ball = self._ball_colours[(self._returns - 1) % len(self._ball_colours)]
            cells[self._ball] = ball
            return cells


class SnakeGame:
    """One player snake game: steer the snake to the food, without hitting a wall or itself

    The snake moves one cell per frame and grows by one cell for each food eaten. Food is only
    placed on cells with a device, so that it is always visible. After a crash the snake is
    shown in the crash colour for a few frames, and a new game starts, so the game keeps
    running when nobody is playing.
    """

    DIRECTIONS = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}
    START_LENGTH = 3
    # Frames the snake is held before it starts moving, and shown after a crash
    START_FRAMES = 2
    GAME_OVER_FRAMES = 4
    # Turns entered faster than the snake moves are applied on the following frames
    MAX_QUEUED_TURNS = 2
    # Room for the starting snake, with a cell to turn into on each side
    MIN_COLS = START_LENGTH + 2
    MIN_ROWS = 3
    # Preferred colours of the head and the food, the first that differs from the body is used
    HEAD_COLOURS = (bytes.fromhex("ffffff"), bytes.fromhex("ffff00"))
    FOOD_COLOURS = (bytes.fromhex("ff0000"), bytes.fromhex("ff00ff"))

    def __init__(
        self, cols: int, rows: int, cells: set[tuple[int, int]], colour: bytes
    ):
        self.cols = cols
        self.rows = rows
        # Cells with a device, where food can be seen
        self._cells = {(x, y) for x, y in cells if 0 <= x < cols and 0 <= y < rows}
        self.colour = colour
        self.head_colour = next(c for c in self.HEAD_COLOURS if c != colour)
        self.food_colour = next(c for c in self.FOOD_COLOURS if c != colour)
        self.best = 0
        self._rng = random.Random()
        self._lock = threading.Lock()
        self._new_game()

    @classmethod
    def supported(cls, layout: Any) -> bool:
        return layout.cols >= cls.MIN_COLS and layout.rows >= cls.MIN_ROWS

    def _new_game(self):
        # Centred, heading right, with the head first
        y = self.rows // 2
        x = (self.cols - self.START_LENGTH) // 2
        self._body = collections.deque(
            (x + i, y) for i in reversed(range(self.START_LENGTH))
        )
        self._direction = self.DIRECTIONS["right"]
        self._turns: collections.deque[tuple[int, int]] = collections.deque()
        self._hold = self.START_FRAMES
        # Frames left showing the end of the game, 0 while playing
        self._over = 0
        self._won = False
        self._food = self._place_food()

    def _place_food(self) -> tuple[int, int] | None:
        free = sorted(self._cells - set(self._body))
        return self._rng.choice(free) if free else None

    def _end(self, won: bool):
        self.best = max(self.best, len(self._body))
        self._won = won
        self._over = self.GAME_OVER_FRAMES

    def turn(self, direction: str):
        if direction not in self.DIRECTIONS:
            raise ValueError("Invalid direction")
        new = self.DIRECTIONS[direction]
        with self._lock:
            if self._over:
                return
            last = self._turns[-1] if self._turns else self._direction
            # Turning back into the body, or continuing straight, changes nothing
            if new in (last, (-last[0], -last[1])):
                return
            if len(self._turns) < self.MAX_QUEUED_TURNS:
                self._turns.append(new)

    def step(self):
        """Advance the snake by one frame"""
        with self._lock:
            if self._over:
                self._over -= 1
                if not self._over:
                    self._new_game()
                return
            if self._hold:
                self._hold -= 1
                return
            if self._turns:
                self._direction = self._turns.popleft()
            (x, y), (dx, dy) = self._body[0], self._direction
            head = (x + dx, y + dy)
            grow = head == self._food
            # The tail moves out of the way, unless the snake grows
            body = list(self._body) if grow else list(self._body)[:-1]
            if (
                not (0 <= head[0] < self.cols and 0 <= head[1] < self.rows)
                or head in body
            ):
                self._end(won=False)
                return
            self._body.appendleft(head)
            if not grow:
                self._body.pop()
                return
            self._food = self._place_food()
            if self._food is None:
                # The snake fills every cell with a device
                self._end(won=True)

    def lit(self) -> dict[tuple[int, int], bytes]:
        """Colour of each lit cell"""
        with self._lock:
            if self._over:
                # The whole snake shows how the game ended, without the food
                colour = self.head_colour if self._won else self.food_colour
                return dict.fromkeys(self._body, colour)
            cells = dict.fromkeys(self._body, self.colour)
            cells[self._body[0]] = self.head_colour
            if self._food is not None:
                cells[self._food] = self.food_colour
            return cells

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "length": len(self._body),
                "best": max(self.best, len(self._body)),
                "state": ("won" if self._won else "crashed")
                if self._over
                else "playing",
            }


class LedController:
    """Drives the LEDs of the devices in the layout in the selected mode

    In `ack` mode the application blinks the LED for each acknowledged TDF packet, enabled by
    its `APP_STATE_LED_FLASH` state. Other modes clear that state and set the LEDs with
    `led_set`, scheduling each frame for a fixed instant through `start_epoch` so that all
    devices change together. Devices take their time from the `sntp_server` service, so frame
    times are based on the local clock.
    """

    MODES = {
        "ack": "ACK",
        "off": "Off",
        "life": "Game of Life",
        "paddle": "Paddle Ball",
        "snake": "Snake",
        "wave": "Wave",
    }
    # Games that need a minimum layout size, and are only offered when it fits
    GAMES = {"paddle": PaddleGame, "snake": SnakeGame}
    # Application state that enables blinking on TDF acknowledgments (APP_STATE_LED_FLASH)
    APP_STATE_LED_FLASH = 128
    # Delay before retrying a device that failed to switch mode
    RETRY_S = 10.0
    ACK_CHECK_S = 2.0
    WORKERS = 8
    INFLIGHT_WAIT_S = 3.0
    # Devices are only returned to ACK mode on exit if they have been heard from recently, with
    # a short timeout and an overall deadline, so that unreachable devices don't delay exiting
    RESTORE_HEARD_S = 10.0
    RESTORE_RPC_TIMEOUT_S = 0.5
    RESTORE_DEADLINE_S = 3.0

    def __init__(self, layout: Any, gateway: "GatewayMonitor", cfg):
        self._layout = layout
        self._gateway = gateway
        self._cfg = cfg
        self._commander = DeviceCommander(
            gateway.mux, self.WORKERS, max(1.0, cfg["lead"])
        )
        # Games need room for their pieces
        self.modes = {
            k: v
            for k, v in self.MODES.items()
            if k not in self.GAMES or self.GAMES[k].supported(layout)
        }
        self._game: PaddleGame | None = None
        self._snake: SnakeGame | None = None
        self._lock = threading.Lock()
        self._mode = cfg["mode"]
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._detail = "starting"
        # Mode each device was switched to, and its reboot count at the time
        self._prepared: dict[int, tuple[str, int]] = {}
        self._retry_at: dict[int, float] = {}

    def set_mode(self, mode: str):
        if mode not in self.modes:
            raise ValueError(f"Unknown LED mode '{mode}'")
        with self._lock:
            if mode != self._mode:
                print(f"[controller] LED mode {self.MODES[mode]}")
                self._mode = mode
                self._detail = "switching"
        self._wake.set()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self._mode,
                "modes": self.modes,
                "detail": self._detail,
            }

    def _set_detail(self, detail: str):
        with self._lock:
            self._detail = detail

    def _current(self) -> str:
        with self._lock:
            return self._mode

    def _wait(self, timeout: float, mode: str) -> bool:
        """Wait, returns False early if stopping or the mode changed"""
        deadline = time.monotonic() + timeout
        while not self._stop.is_set() and self._current() == mode:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            self._wake.wait(remaining)
            self._wake.clear()
        return False

    def _active(self) -> dict[int, int]:
        """Observed boot count of the layout devices heard from recently"""
        states, _ = self._gateway.device_states()
        return {
            i: s["boots"]
            for i, s in states.items()
            if i in self._layout and s["last_rx_age_s"] < GatewayMonitor.DEVICE_ACTIVE_S
        }

    def _needs_prepare(self, infuse_id: int, mode: str, boots: int) -> bool:
        prepared = self._prepared.get(infuse_id)
        if prepared is None or prepared[0] != mode:
            return True
        # The application sets APP_STATE_LED_FLASH again on boot
        return mode != "ack" and boots != prepared[1]

    def _due(self, infuse_id: int) -> bool:
        return time.monotonic() >= self._retry_at.get(infuse_id, 0.0)

    def _record(self, infuse_id: int, mode: str, boots: int, ok: bool):
        if ok:
            self._prepared[infuse_id] = (mode, boots)
            self._retry_at.pop(infuse_id, None)
        else:
            self._prepared.pop(infuse_id, None)
            self._retry_at[infuse_id] = time.monotonic() + self.RETRY_S

    def _enable_ack(self, infuse_id: int, timeout: float | None = None) -> bool:
        # Turning the LED off also cancels any frame scheduled for the future
        params = led_set_params(b"")
        if self._commander.run(infuse_id, rpc_defs.led_set, params, timeout) != 0:
            return False
        params = state_update_params(self.APP_STATE_LED_FLASH, 0)
        return (
            self._commander.run(
                infuse_id, rpc_defs.infuse_states_update, params, timeout
            )
            == 0
        )

    def _run_ack(self):
        while True:
            active = self._active()
            todo = {
                i: r
                for i, r in active.items()
                if self._needs_prepare(i, "ack", r) and self._due(i)
            }
            futures = {i: self._commander.submit(self._enable_ack, i) for i in todo}
            for i, future in futures.items():
                self._record(i, "ack", todo[i], future.result())
            ready = sum(1 for i in active if self._prepared.get(i, ("",))[0] == "ack")
            pending = len(active) - ready
            self._set_detail(
                f"{ready}/{len(active)} active devices blinking on acknowledgments"
                + (f", {pending} pending" if pending else "")
            )
            if not self._wait(self.ACK_CHECK_S, "ack"):
                return

    def _set_frame(
        self, infuse_id: int, prepare: bool, colour: bytes, t_display: float
    ) -> bool:
        if prepare:
            # Stop the application driving the LED (also turns it off)
            params = state_update_params(self.APP_STATE_LED_FLASH, 0xFFFF)
            if (
                self._commander.run(infuse_id, rpc_defs.infuse_states_update, params)
                != 0
            ):
                return False
        rc = self._commander.run(
            infuse_id, rpc_defs.led_set, led_set_params(colour, t_display)
        )
        if rc == RPCError.TIME_UNKNOWN:
            # Not yet synchronised, display immediately instead
            rc = self._commander.run(
                infuse_id, rpc_defs.led_set, led_set_params(colour)
            )
        return rc == 0

    def _run_frames(self, mode: str, frames, period: float, lead: float):
        """Display frames (cells to light and a status line) at a fixed rate

        The cells to light are either a set, lit in the configured colour, or a mapping from
        each cell to its colour.

        Frames don't wait for their commands to complete, so that a slow or unreachable device
        doesn't hold up the others. Devices with a command in flight are skipped, and brought up
        to date by a later frame once the command completes.
        """
        colour = self._cfg["colour"]
        # Displayed colour of each device (empty when off), None if unknown
        shown: dict[int, bytes | None] = {}
        inflight: dict[
            int, tuple[bytes, bool, int | None, concurrent.futures.Future]
        ] = {}
        t_display = time.time() + lead
        try:
            for lit, detail in frames:
                if not isinstance(lit, dict):
                    lit = dict.fromkeys(lit, colour)
                # Commands that completed since the previous frame
                failed = 0
                for infuse_id, (want, prepare, boots, future) in list(inflight.items()):
                    if not future.done():
                        continue
                    del inflight[infuse_id]
                    ok = future.result()
                    shown[infuse_id] = want if ok else None
                    if prepare or not ok:
                        self._record(infuse_id, mode, boots, ok)
                    failed += not ok
                behind = len(inflight)

                active = self._active()
                # Devices given by MAC address join once their device ID is known
                for cell, infuse_id in self._layout.ids().items():
                    if infuse_id not in active:
                        shown.pop(infuse_id, None)
                        continue
                    if infuse_id in inflight:
                        continue
                    boots = active[infuse_id]
                    prepare = self._needs_prepare(infuse_id, mode, boots)
                    if prepare and not self._due(infuse_id):
                        continue
                    want = lit.get(cell, b"")
                    if prepare or shown.get(infuse_id) != want:
                        future = self._commander.submit(
                            self._set_frame, infuse_id, prepare, want, t_display
                        )
                        inflight[infuse_id] = (want, prepare, boots, future)
                self._set_detail(
                    f"{detail} · {len(active)} active devices"
                    + (f" · {failed} commands failed" if failed else "")
                    + (f" · {behind} devices behind" if behind else "")
                )

                # Send the next frame `lead` seconds before it is displayed
                t_display += period
                if time.time() > t_display - lead:
                    t_display = time.time() + lead
                if not self._wait(t_display - lead - time.time(), mode):
                    return
        finally:
            # Don't let late commands from this mode overwrite the next one. Commands are
            # bounded by the RPC timeout, this only guards against a stuck gateway.
            concurrent.futures.wait(
                [job[3] for job in inflight.values()], timeout=self.INFLIGHT_WAIT_S
            )

    def _wave_frames(self):
        """Sine wave travelling left to right, one cell per column"""
        cols, rows = self._layout.cols, self._layout.rows
        # Long enough that the wave moves at most one row per column
        wavelength = max(6, 3 * rows)
        amplitude = (rows - 1) / 2
        phase = 0
        while True:
            lit = set()
            for x in range(cols):
                angle = 2 * math.pi * (x - phase) / wavelength
                lit.add((x, math.floor(amplitude * (1 - math.sin(angle)) + 0.5)))
            yield lit, "Wave"
            phase = (phase + 1) % wavelength

    def _life_frames(self):
        board = LifeBoard(self._layout, self._cfg["wrap"])
        rng = random.Random()
        density = self._cfg["density"]
        history: list[frozenset] = []
        alive = board.random(density, rng)
        generation = 0
        while True:
            yield alive, f"Generation {generation}, {len(alive)} alive"
            generation += 1
            # Restart with a new random board once the game dies out or repeats
            history = (history + [frozenset(alive)])[-12:]
            alive = board.step(alive)
            if not alive or frozenset(alive) in history:
                alive = board.random(density, rng)
                history = []
                generation = 0

    @staticmethod
    def _paddle_frames(game: PaddleGame):
        while True:
            yield game.lit(), "Paddle Ball"
            game.step()

    def paddle_move(self, player: str, step: int):
        with self._lock:
            game = self._game
        if game is None:
            raise RuntimeError("Paddle Ball is not running")
        game.move(player, step)

    def _court(self, mode: str, game: Any) -> dict[str, Any]:
        """State of a game for its webpage court"""
        return {
            "available": mode in self.modes,
            "running": game is not None,
            "cols": self._layout.cols,
            "rows": self._layout.rows,
            "devices": sorted((d.x, d.y) for d in self._layout.devices),
            # Lit cells and their colours, as [x, y, "rrggbb"]
            "lit": []
            if game is None
            else [[x, y, c.hex()] for (x, y), c in sorted(game.lit().items())],
        }

    def paddle_state(self) -> dict[str, Any]:
        with self._lock:
            game = self._game
        return self._court("paddle", game)

    @staticmethod
    def _snake_frames(game: SnakeGame):
        while True:
            status = game.status()
            if status["state"] == "playing":
                detail = f"Snake · length {status['length']}"
            else:
                detail = f"Snake · {status['state']} at length {status['length']}"
            yield game.lit(), f"{detail} · best {status['best']}"
            game.step()

    def snake_turn(self, direction: str):
        with self._lock:
            game = self._snake
        if game is None:
            raise RuntimeError("Snake is not running")
        game.turn(direction)

    def snake_state(self) -> dict[str, Any]:
        with self._lock:
            game = self._snake
        state = self._court("snake", game)
        if game is not None:
            state.update(game.status())
        return state

    def run(self):
        while not self._stop.is_set():
            mode = self._current()
            # Retry devices immediately after a mode change
            self._retry_at.clear()
            if mode == "ack":
                self._run_ack()
            elif mode == "life":
                self._run_frames(
                    mode, self._life_frames(), self._cfg["period"], self._cfg["lead"]
                )
            elif mode == "paddle":
                game = PaddleGame(
                    self._layout.cols, self._layout.rows, self._cfg["colour"]
                )
                with self._lock:
                    self._game = game
                self._run_frames(
                    mode,
                    self._paddle_frames(game),
                    self._cfg["frame_period"],
                    self._cfg["frame_lead"],
                )
                with self._lock:
                    self._game = None
            elif mode == "snake":
                snake = SnakeGame(
                    self._layout.cols,
                    self._layout.rows,
                    {(d.x, d.y) for d in self._layout.devices},
                    self._cfg["colour"],
                )
                with self._lock:
                    self._snake = snake
                self._run_frames(
                    mode,
                    self._snake_frames(snake),
                    self._cfg["frame_period"],
                    self._cfg["frame_lead"],
                )
                with self._lock:
                    self._snake = None
            elif mode == "wave":
                self._run_frames(
                    mode,
                    self._wave_frames(),
                    self._cfg["frame_period"],
                    self._cfg["frame_lead"],
                )
            elif mode == "off":
                # Devices are switched off when first prepared, later frames send nothing
                self._run_frames(
                    mode,
                    itertools.repeat((set(), "LEDs off")),
                    self._cfg["period"],
                    self._cfg["lead"],
                )

    def stop(self):
        self._stop.set()
        self._wake.set()

    def _restore_ack(self):
        restore = [i for i, (mode, _) in self._prepared.items() if mode != "ack"]
        if not restore:
            return
        states, _ = self._gateway.device_states()
        ages = {i: s["last_rx_age_s"] for i, s in states.items()}
        # Most recently heard first, as they are the most likely to respond
        reachable = sorted(
            (
                i
                for i in restore
                if ages.get(i, self.RESTORE_HEARD_S) < self.RESTORE_HEARD_S
            ),
            key=ages.__getitem__,
        )
        skipped = len(restore) - len(reachable)
        print(
            f"[controller] restoring ACK LED mode on {len(reachable)} devices"
            + (f" ({skipped} not heard from recently)" if skipped else "")
            + ", Ctrl+C to skip"
        )
        futures = [
            self._commander.submit(self._enable_ack, i, self.RESTORE_RPC_TIMEOUT_S)
            for i in reachable
        ]
        done, pending = concurrent.futures.wait(
            futures, timeout=self.RESTORE_DEADLINE_S
        )
        failed = len(pending) + sum(1 for f in done if not f.result())
        if failed:
            print(f"[controller] ACK LED mode not restored on {failed} devices")

    def close(self):
        """Return the devices to blinking on acknowledgments, after `run` has returned"""
        try:
            self._restore_ack()
        except KeyboardInterrupt:
            # Don't wait for commands in progress either
            self._commander.close(wait=False)
            raise
        self._commander.close()


class AckRequestController:
    """Selects whether the devices request an acknowledgment for each TDF packet

    Controlled by the `APP_STATE_ACK_REQUEST` application state, which the application sets on
    boot. Without acknowledgment requests, the server doesn't respond to each report, roughly
    halving the airtime they use, and `ack` LED mode blinks when each packet is sent.
    """

    APP_STATE_ACK_REQUEST = 129
    CHECK_S = 2.0
    RETRY_S = 10.0
    WORKERS = 4
    RPC_TIMEOUT_S = 1.0

    def __init__(self, layout: Any, gateway: "GatewayMonitor", enabled: bool):
        self._layout = layout
        self._gateway = gateway
        self._commander = DeviceCommander(gateway.mux, self.WORKERS, self.RPC_TIMEOUT_S)
        self._lock = threading.Lock()
        self._enabled = enabled
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._detail = "starting"
        # State each device was switched to, and its reboot count at the time
        self._applied: dict[int, tuple[bool, int]] = {}
        self._retry_at: dict[int, float] = {}

    def set_enabled(self, enabled: bool):
        with self._lock:
            if enabled != self._enabled:
                print(
                    f"[controller] TDF acknowledgment requests {'on' if enabled else 'off'}"
                )
                self._enabled = enabled
                self._detail = "switching"
                self._retry_at.clear()
        self._wake.set()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"enabled": self._enabled, "detail": self._detail}

    def _needs_update(self, infuse_id: int, enabled: bool, boots: int) -> bool:
        applied = self._applied.get(infuse_id)
        if applied is None or applied[0] != enabled:
            return True
        # The application sets APP_STATE_ACK_REQUEST again on boot
        return not enabled and boots != applied[1]

    def _update(
        self, infuse_id: int, enabled: bool, timeout: float | None = None
    ) -> bool:
        params = state_update_params(
            self.APP_STATE_ACK_REQUEST, 0 if enabled else 0xFFFF
        )
        return (
            self._commander.run(
                infuse_id, rpc_defs.infuse_states_update, params, timeout
            )
            == 0
        )

    def run(self):
        while not self._stop.is_set():
            with self._lock:
                enabled = self._enabled
            states, _ = self._gateway.device_states()
            active = {
                i: s["boots"]
                for i, s in states.items()
                if i in self._layout
                and s["last_rx_age_s"] < GatewayMonitor.DEVICE_ACTIVE_S
            }
            now = time.monotonic()
            todo = {
                i: boots
                for i, boots in active.items()
                if self._needs_update(i, enabled, boots)
                and now >= self._retry_at.get(i, 0.0)
            }
            futures = {
                i: self._commander.submit(self._update, i, enabled) for i in todo
            }
            for i, future in futures.items():
                if future.result():
                    self._applied[i] = (enabled, todo[i])
                    self._retry_at.pop(i, None)
                else:
                    self._applied.pop(i, None)
                    self._retry_at[i] = time.monotonic() + self.RETRY_S
            ready = sum(
                1 for i in active if self._applied.get(i, (None,))[0] == enabled
            )
            pending = len(active) - ready
            with self._lock:
                if enabled == self._enabled:
                    self._detail = (
                        f"{ready}/{len(active)} active devices "
                        + ("requesting" if enabled else "not requesting")
                        + " acknowledgments"
                        + (f", {pending} pending" if pending else "")
                    )
            self._wake.wait(self.CHECK_S)
            self._wake.clear()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def _restore(self):
        restore = [i for i, (enabled, _) in self._applied.items() if not enabled]
        if not restore:
            return
        states, _ = self._gateway.device_states()
        ages = {i: s["last_rx_age_s"] for i, s in states.items()}
        reachable = [
            i
            for i in restore
            if ages.get(i, LedController.RESTORE_HEARD_S)
            < LedController.RESTORE_HEARD_S
        ]
        print(
            f"[controller] restoring TDF acknowledgment requests on {len(reachable)} devices"
        )
        futures = [
            self._commander.submit(
                self._update, i, True, LedController.RESTORE_RPC_TIMEOUT_S
            )
            for i in reachable
        ]
        done, pending = concurrent.futures.wait(
            futures, timeout=LedController.RESTORE_DEADLINE_S
        )
        failed = len(pending) + sum(1 for f in done if not f.result())
        if failed:
            print(
                f"[controller] acknowledgment requests not restored on {failed} devices"
            )

    def close(self):
        """Return the devices to requesting acknowledgments, after `run` has returned"""
        try:
            self._restore()
        except KeyboardInterrupt:
            self._commander.close(wait=False)
            raise
        self._commander.close()


def rpc_error_str(rc: int) -> str:
    """Name of an RPC return code (Infuse-IoT error or negative errno)"""
    try:
        return RPCError(rc).name
    except ValueError:
        return errno.errorcode.get(-rc, str(rc))


class ZperfRunner:
    """Runs `zperf_upload` tests on devices, to the `iperf_server` service

    Tests on different devices can run in parallel. They share the radio channel, so each
    result records the most tests that were running at once during it.
    """

    # Time allowed for the device to respond after the test duration
    RESPONSE_MARGIN_S = 15.0
    MAX_DURATION_S = 60
    # zperf headers in each UDP datagram (struct zperf_udp_datagram and struct
    # zperf_client_hdr_from_server), added to the payload size of UDP tests (as zperf_upload)
    UDP_HEADERS = 40
    # Devices clamp packets to CONFIG_NET_ZPERF_MAX_PACKET_SIZE, including the zperf headers of
    # UDP tests, so this must match apps/monitor_pixel/prj.conf. Larger payloads would be
    # silently reduced.
    MAX_PACKET_SIZE = 1440
    MAX_PAYLOAD_SIZE = MAX_PACKET_SIZE - UDP_HEADERS

    @dataclasses.dataclass
    class Running:
        started: float
        end: float
        # Most tests running at once (including this one) since it started
        parallel: int = 1

    def __init__(self, mux: LocalClientMux, server: str | None, port: int):
        self._mux = mux
        # Fixed by the configuration, the address the devices use to reach the iperf server
        self._server = server
        self._port = port
        self._defaults = {
            "protocol": "udp",
            "duration_s": 5,
            "rate_kbps": 1000,
            "payload_size": 1400,
        }
        self._lock = threading.Lock()
        self._running: dict[int, ZperfRunner.Running] = {}
        self._results: dict[int, dict[str, Any]] = {}

    def _options(self, raw: dict[str, Any]) -> dict[str, Any]:
        options = dict(self._defaults)
        options.update({k: v for k, v in raw.items() if k in self._defaults})
        options["address"] = self._server
        options["port"] = self._port
        if options["protocol"] not in ("udp", "tcp"):
            raise ValueError("Protocol must be 'udp' or 'tcp'")
        limits = {
            "duration_s": (1, self.MAX_DURATION_S),
            "rate_kbps": (1, 100_000),
            "payload_size": (16, self.MAX_PAYLOAD_SIZE),
        }
        for key, (lo, hi) in limits.items():
            options[key] = int(options[key])
            if not lo <= options[key] <= hi:
                raise ValueError(f"'{key}' must be between {lo} and {hi}")
        return options

    @classmethod
    def _request(cls, options: dict[str, Any]) -> bytes:
        udp = options["protocol"] == "udp"
        peer = rpc_defs.rpc_struct_sockaddr(
            sin_family=AddressFamily.AF_INET,
            sin_port=socket.htons(options["port"]),
            sin_addr=(16 * ctypes.c_uint8)(
                *ipaddress.IPv4Address(options["address"]).packed
            ),
            scope_id=0,
        )
        return bytes(
            rpc_defs.zperf_upload.request(
                peer_address=peer,
                sock_type=SockType.SOCK_DGRAM if udp else SockType.SOCK_STREAM,
                data_source=rpc_defs.rpc_enum_zperf_data_source.CONSTANT,
                duration_ms=1000 * options["duration_s"],
                rate_kbps=options["rate_kbps"],
                packet_size=options["payload_size"] + (cls.UDP_HEADERS if udp else 0),
            )
        )

    def start(self, infuse_id: int, raw_options: dict[str, Any]):
        if self._server is None:
            raise RuntimeError(
                "No iperf server address for the devices, set 'address' in the "
                "configuration"
            )
        options = self._options(raw_options)
        with self._lock:
            if infuse_id in self._running:
                raise RuntimeError(f"A test is already running on {infuse_id:#x}")
            now = time.time()
            self._running[infuse_id] = self.Running(now, now + options["duration_s"])
            for running in self._running.values():
                running.parallel = max(running.parallel, len(self._running))
            self._results.pop(infuse_id, None)
        print(
            f"[controller] zperf {options['protocol'].upper()} test on {infuse_id:#x} "
            f"to {options['address']}:{options['port']} for {options['duration_s']}s"
        )
        # Daemon thread, so that exiting doesn't wait for a test in progress
        threading.Thread(
            target=self._run, args=(infuse_id, options), name="zperf", daemon=True
        ).start()

    def _run(self, infuse_id: int, options: dict[str, Any]):
        start = time.time()
        # Each test has its own channel, as the responses are filtered by request
        client = self._mux.channel(rx_timeout=1.0)
        try:
            rc, response = run_rpc(
                client,
                infuse_id,
                rpc_defs.zperf_upload,
                self._request(options),
                options["duration_s"] + self.RESPONSE_MARGIN_S,
            )
            result = self._result(rc, response, options)
        except Exception as e:  # noqa: BLE001 pylint: disable=broad-exception-caught
            # Reported on the webpage rather than ending the worker
            result = {"error": f"{type(e).__name__}: {e}"}
        finally:
            client.close()
        result.update(
            {
                "protocol": options["protocol"],
                "duration_s": options["duration_s"],
                "rate_kbps": options["rate_kbps"],
                "finished": time.time(),
                "elapsed_s": round(time.time() - start, 1),
            }
        )
        print(
            f"[controller] zperf on {infuse_id:#x}: "
            + (
                result["error"]
                if "error" in result
                else f"{result['throughput_kbps']:.1f} kbps"
            )
        )
        with self._lock:
            result["parallel"] = self._running.pop(infuse_id).parallel
            self._results[infuse_id] = result

    @staticmethod
    def _result(rc: int | None, response: Any, options: dict[str, Any]) -> dict:
        if rc is None:
            return {"error": "No response from device"}
        if rc != 0:
            return {"error": f"Failed ({rpc_error_str(rc)})"}
        seconds = response.client_time_in_us / 1_000_000
        result: dict[str, Any] = {
            "throughput_kbps": round(8 * response.total_len / seconds / 1000, 1)
            if seconds > 0
            else 0.0,
            "bytes": response.total_len,
            "client_time_s": round(seconds, 2),
            "packets_sent": response.nb_packets_sent,
            "packet_errors": response.nb_packets_errors,
        }
        if options["protocol"] == "udp":
            sent = response.nb_packets_sent
            result.update(
                {
                    # Reported by the server
                    "packets_received": response.nb_packets_rcvd,
                    "packets_lost": response.nb_packets_lost,
                    "loss_pct": round(100 * response.nb_packets_lost / sent, 2)
                    if sent
                    else None,
                    "jitter_ms": round(response.jitter_in_us / 1000, 2),
                }
            )
        return result

    def state(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            running = {
                f"{i:#x}": {
                    "elapsed_s": round(now - r.started, 1),
                    "remaining_s": round(max(r.end - now, 0), 1),
                    "parallel": r.parallel,
                }
                for i, r in self._running.items()
            }
            return {
                "server": None
                if self._server is None
                else {"address": self._server, "port": self._port},
                "defaults": self._defaults,
                "running": running,
                "results": {
                    f"{i:#x}": {**r, "age_s": round(now - r["finished"], 1)}
                    for i, r in self._results.items()
                },
            }

    def reset(self):
        """Forget the results of completed tests"""
        with self._lock:
            self._results.clear()

    def close(self):
        """Tests in progress are abandoned, their threads end with the process"""


@dataclasses.dataclass
class FirmwareUpdate:
    """Progress of updating a device to the selected release"""

    target: str
    # queued, downloading, rebooting, failed or unavailable
    state: str
    detail: str = ""
    # Download in progress, the RPC return code once it completes (None on no response)
    thread: threading.Thread | None = None
    result: int | None = None
    # Observed boot count when the download completed, to detect the reboot
    boots: int = 0
    # Rebooting: time to give up waiting for the new build. Failed: time to retry.
    until: float = 0.0


class FirmwareController:
    """Updates the devices to the selected release with CPatch diffs

    Releases and the diffs between them are described by `releases.yaml` in the coap_server
    directory, written by `demo_build.py`. Each active device that announces a build other than
    the selected release downloads the diff from its build with the `coap_download` RPC,
    which applies it and reboots the device. Devices running builds without a diff to the
    selected release are left alone. Unlike the LED modes, devices don't need a position, so
    devices outside the layout are updated too.
    """

    INDEX_NAME = "releases.yaml"
    CHECK_S = 2.0
    # Default limit on downloads at once. The diffs are small, but downloads share the radio
    # channel with every other device.
    DEFAULT_MAX_PARALLEL = 16
    BLOCK_TIMEOUT_MS = 2000
    # Download and validation of the patch, which can be slow on a busy channel
    RPC_TIMEOUT_S = 300.0
    # Time for an updated device to reboot and announce its new build
    REBOOT_TIMEOUT_S = 120.0
    RETRY_S = 30.0

    def __init__(
        self,
        gateway: "GatewayMonitor",
        directory: pathlib.Path,
        server: tuple[str, int] | None,
        unavailable: str | None,
        max_parallel: int = DEFAULT_MAX_PARALLEL,
    ):
        self._gateway = gateway
        self._index_path = directory / self.INDEX_NAME
        self._server = server
        self._max_parallel = max_parallel
        # Why updates can't be run, if they can't
        self._unavailable = unavailable
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._index_mtime: float | None = None
        self._index_error: str | None = None
        self._releases: dict[str, dict[str, str]] = {}
        # Diffs by the (from, to) git hashes
        self._diffs: dict[tuple[str, str], dict[str, Any]] = {}
        # Git hash of the selected release, None to leave devices on their current build
        self._target: str | None = None
        self._updates: dict[int, FirmwareUpdate] = {}
        self._detail = ""

    def _load_index(self):
        """Reload the release index when `demo_build.py` rewrites it"""
        try:
            mtime = self._index_path.stat().st_mtime
        except FileNotFoundError:
            mtime = None
        if mtime == self._index_mtime:
            return
        self._index_mtime = mtime
        releases: dict[str, dict[str, str]] = {}
        diffs: dict[tuple[str, str], dict[str, Any]] = {}
        error = None
        if mtime is None:
            error = f"No releases, build them with demo_build.py ({self._index_path})"
        else:
            try:
                with self._index_path.open("r", encoding="utf-8") as f:
                    index = yaml.safe_load(f) or {}
                for r in index.get("releases", []):
                    git_hash = str(r["git_hash"]).lower()
                    releases[git_hash] = {
                        "git_hash": git_hash,
                        "version": str(r["version"]),
                        "description": str(r.get("description", "")),
                    }
                for d in index.get("diffs", []):
                    diffs[(str(d["from"]).lower(), str(d["to"]).lower())] = {
                        "resource": str(d["resource"]),
                        "length": int(d["length"]),
                        "crc": int(d["crc"]),
                    }
            except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as e:
                error = f"Invalid release index {self._index_path}: {e}"
                releases, diffs = {}, {}
        with self._lock:
            self._releases = releases
            self._diffs = diffs
            self._index_error = error
            if self._target is not None and self._target not in releases:
                print("[controller] selected release removed from the index")
                self._target = None
        print(
            f"[controller] {error}"
            if error
            else f"[controller] loaded {len(releases)} releases, {len(diffs)} diffs"
        )

    def set_target(self, target: str | None):
        with self._lock:
            if target is not None:
                target = target.lower()
                if self._unavailable:
                    raise RuntimeError(self._unavailable)
                if target not in self._releases:
                    raise ValueError(f"Unknown release '{target}'")
            if target != self._target:
                release = self._releases.get(target or "")
                print(
                    "[controller] firmware "
                    + (
                        f"{release['version']}+{target}"
                        if release
                        else "unmanaged (devices keep their build)"
                    )
                )
                self._target = target
                # Failed updates are retried immediately with the new selection. Devices that
                # are downloading or rebooting keep their state, as they can't take another
                # update until they announce the build they rebooted into.
                self._updates = {
                    i: u
                    for i, u in self._updates.items()
                    if u.thread is not None or u.state == "rebooting"
                }
                self._detail = "switching"
        self._wake.set()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "target": self._target,
                "releases": list(self._releases.values()),
                "detail": self._detail,
                "error": self._unavailable or self._index_error,
            }

    def device_updates(self) -> dict[int, dict[str, Any]]:
        """Update state of the devices that are not on the selected release"""
        with self._lock:
            return {
                i: {
                    "state": u.state,
                    "version": self._releases.get(u.target, {}).get("version"),
                    "detail": u.detail,
                }
                for i, u in self._updates.items()
            }

    def _download(self, infuse_id: int, update: FirmwareUpdate, diff: dict[str, Any]):
        assert self._server is not None
        address, port = self._server
        params = (
            bytes(
                rpc_defs.coap_download.request(
                    address.encode("utf-8"),
                    port,
                    self.BLOCK_TIMEOUT_MS,
                    rpc_defs.rpc_enum_file_action.APP_CPATCH,
                    diff["length"],
                    diff["crc"],
                )
            )
            + diff["resource"].encode("utf-8")
            + b"\0"
        )
        print(f"[controller] updating {infuse_id:#x} with {diff['resource']}")
        # Each download has its own channel, as the responses are filtered by request
        client = self._gateway.mux.channel(rx_timeout=1.0)
        try:
            rc, _ = run_rpc(
                client, infuse_id, rpc_defs.coap_download, params, self.RPC_TIMEOUT_S
            )
        except Exception:  # noqa: BLE001 pylint: disable=broad-exception-caught
            rc = None
        finally:
            client.close()
        print(
            f"[controller] update of {infuse_id:#x}: "
            + (
                "no response"
                if rc is None
                else "done"
                if rc == 0
                else rpc_error_str(rc)
            )
        )
        with self._lock:
            update.result = rc
            update.thread = None
        self._wake.set()

    def _update(self):
        states, _ = self._gateway.device_states()
        now = time.monotonic()
        with self._lock:
            target = self._target
            release = self._releases.get(target or "")
            # Downloads that completed since the last pass
            for infuse_id, u in self._updates.items():
                if u.state != "downloading" or u.thread is not None:
                    continue
                if u.result == 0:
                    u.state = "rebooting"
                    u.detail = "Applying the update and rebooting"
                    u.boots = states.get(infuse_id, {}).get("boots", 0)
                    u.until = now + self.REBOOT_TIMEOUT_S
                else:
                    u.state = "failed"
                    u.detail = (
                        "No response to the download"
                        if u.result is None
                        else f"Download failed ({rpc_error_str(u.result)})"
                    )
                    u.until = now + self.RETRY_S

            downloading = sum(1 for u in self._updates.values() if u.thread is not None)
            on_target = 0
            active_ids = []
            for infuse_id, s in states.items():
                if (
                    s["last_rx_age_s"] >= GatewayMonitor.DEVICE_ACTIVE_S
                    or s["git_hash"] is None
                ):
                    continue
                active_ids.append(infuse_id)
                u = self._updates.get(infuse_id)
                if u is not None and u.thread is not None:
                    # Download in progress, which can't be cancelled
                    continue
                if u is not None and u.state == "rebooting":
                    # Until the device announces the build it rebooted into, its announced
                    # build is stale, whatever release is now selected
                    if s["git_hash"] == u.target:
                        # Update applied, compare against the current selection below
                        del self._updates[infuse_id]
                        u = None
                    else:
                        if s["boots"] != u.boots:
                            u.state = "failed"
                            u.detail = "Rebooted without the update applied"
                            u.until = now + self.RETRY_S
                        elif now >= u.until:
                            u.state = "failed"
                            u.detail = "No announce from the updated build"
                            u.until = now
                        continue
                if target is None or s["git_hash"] == target:
                    on_target += target is not None
                    self._updates.pop(infuse_id, None)
                    continue
                if (
                    u is not None
                    and u.target == target
                    and u.state == "failed"
                    and now < u.until
                ):
                    continue
                diff = self._diffs.get((s["git_hash"], target))
                if diff is None:
                    self._updates[infuse_id] = FirmwareUpdate(
                        target,
                        "unavailable",
                        f"No diff from {s['version']}+{s['git_hash']}",
                    )
                    continue
                if self._unavailable or downloading >= self._max_parallel:
                    self._updates[infuse_id] = FirmwareUpdate(
                        target,
                        "queued",
                        self._unavailable or "Waiting for other downloads",
                    )
                    continue
                u = FirmwareUpdate(
                    target, "downloading", f"Downloading {diff['resource']}"
                )
                u.thread = threading.Thread(
                    target=self._download,
                    args=(infuse_id, u, diff),
                    name="firmware-download",
                    # Exiting doesn't wait for downloads in progress
                    daemon=True,
                )
                self._updates[infuse_id] = u
                downloading += 1
                u.thread.start()

            # Forget devices that stopped being active, unless they are downloading or have
            # not yet had time to reboot
            for infuse_id in [
                i
                for i, u in self._updates.items()
                if i not in active_ids
                and u.thread is None
                and (u.state != "rebooting" or now >= u.until)
            ]:
                del self._updates[infuse_id]

            if release is None:
                self._detail = "Devices keep their current build"
                return
            counts: dict[str, int] = {}
            for u in self._updates.values():
                counts[u.state] = counts.get(u.state, 0) + 1
            parts = [
                f"{on_target}/{len(active_ids)} active devices on {release['version']}"
            ]
            for state in (
                "downloading",
                "queued",
                "rebooting",
                "failed",
                "unavailable",
            ):
                if counts.get(state):
                    parts.append(
                        f"{counts[state]} "
                        + ("without a diff" if state == "unavailable" else state)
                    )
            self._detail = " · ".join(parts)

    def run(self):
        while not self._stop.is_set():
            self._load_index()
            self._update()
            self._wake.wait(self.CHECK_S)
            self._wake.clear()

    def stop(self):
        """Downloads in progress are abandoned, their threads end with the process"""
        self._stop.set()
        self._wake.set()


class SubCommand(InfuseCommand):
    @classmethod
    def add_parser(cls, parser: argparse.ArgumentParser):
        parser.add_argument(
            "config", type=ValidFile, help="Demo YAML configuration file"
        )

    def __init__(self, args: argparse.Namespace):
        super().__init__(args)
        config_path = pathlib.Path(args.config).resolve()
        with config_path.open("r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
        try:
            self._load_config(config, config_path.parent)
        except ConfigError as e:
            sys.exit(f"{config_path}: {e}")
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    @staticmethod
    def _section(config: dict, name: str, allowed: set[str]) -> dict:
        section = config.get(name) or {}
        if not isinstance(section, dict):
            raise ConfigError(f"'{name}' must be a mapping")
        if unknown := set(section) - allowed:
            raise ConfigError(f"Unknown keys in '{name}': {', '.join(sorted(unknown))}")
        return section

    def _load_config(self, config: dict, base: pathlib.Path):
        if unknown := set(config) - {
            "web",
            "layout",
            "leds",
            "address",
            "services",
            "release",
            "router",
        }:
            raise ConfigError(f"Unknown top level keys: {', '.join(sorted(unknown))}")
        # Address of this machine on the device network, for devices to reach the services
        address = config.get("address")
        try:
            self.address = str(ipaddress.IPv4Address(str(address))) if address else None
        except ValueError as e:
            raise ConfigError("'address' must be an IPv4 address") from e
        if self.address == "0.0.0.0":
            raise ConfigError("'address' must be the address devices use, not 0.0.0.0")

        # Services listen on every interface unless configured otherwise
        web_cfg = self._section(
            config,
            "web",
            {"host", "port", "title", "event_logo", "username", "password"},
        )
        self._web_host = str(web_cfg.get("host", "0.0.0.0"))
        self._web_port = int(web_cfg.get("port", 8080))
        self._web_title = str(web_cfg.get("title") or "WiFi HaLow")
        # HTTP Basic authentication for every page and API request, when configured
        self._web_auth: tuple[bytes, bytes] | None = None
        username = web_cfg.get("username")
        password = web_cfg.get("password")
        if (username is None) != (password is None):
            raise ConfigError("'web.username' and 'web.password' must be set together")
        if username is not None:
            username, password = str(username), str(password)
            if not username or not password:
                raise ConfigError("'web.username' and 'web.password' must not be empty")
            if ":" in username:
                raise ConfigError("'web.username' must not contain ':'")
            self._web_auth = (username.encode(), password.encode())
        # Logo of the event that the demo is shown at, not distributed with the controller
        self._event_logo: pathlib.Path | None = None
        if logo := web_cfg.get("event_logo"):
            self._event_logo = (base / str(logo)).resolve()
            if not self._event_logo.is_file():
                raise ConfigError(f"'web.event_logo' not found: {self._event_logo}")

        self._layout = self._load_layout(config, base)
        self.release = self._load_release(config, base)
        self._router = self._load_router(config)

        services = self._section(
            config,
            "services",
            {"gateway_udp", "sntp_server", "coap_server", "iperf_server"},
        )
        common = {"enabled", "restart", "host", "port", "args"}

        def path(section: dict, name: str, key: str) -> pathlib.Path:
            if key not in section:
                raise ConfigError(f"'services.{name}.{key}' is required")
            return (base / str(section[key])).resolve()

        def infuse(tool: str, section: dict, extra: list[str]) -> list[str]:
            argv = [sys.executable, "-m", "infuse_iot", tool, *extra]
            argv += ["--host", str(section.get("host", "0.0.0.0"))]
            if "port" in section:
                argv += ["--port", str(section["port"])]
            raw = section.get("args", [])
            if not isinstance(raw, list):
                raise ConfigError(f"'services.{tool}.args' must be a list")
            return argv + [str(a) for a in raw]

        self._services: list[Service] = []
        self._gateway: GatewayMonitor | None = None

        gw = self._section(
            services, "gateway_udp", common | {"key", "network_id", "server_port"}
        )
        if gw.get("enabled", True):
            server_port = int(gw.get("server_port", default_multicast_address()[1]))
            extra = [
                "--key",
                str(path(gw, "gateway_udp", "key")),
                "--server-port",
                str(server_port),
            ]
            if "network_id" in gw:
                extra += ["--network-id", str(gw["network_id"])]
            service = Service(
                "gateway_udp",
                infuse("gateway_udp", gw, extra),
                base,
                gw.get("restart", True),
            )
            self._gateway = GatewayMonitor(service, server_port, self._layout)
            self._services.append(service)

        self._leds: LedController | None = None
        self._acks: AckRequestController | None = None
        leds = self._load_leds(config)
        if self._gateway is not None:
            self._leds = LedController(self._layout, self._gateway, leds)
            self._acks = AckRequestController(
                self._layout, self._gateway, leds["ack_request"]
            )

        sntp = self._section(services, "sntp_server", common)
        if sntp.get("enabled", True):
            service = Service(
                "sntp_server",
                infuse("sntp_server", sntp, ["--quiet"]),
                base,
                sntp.get("restart", True),
            )
            sntp_address = (
                probe_address(str(sntp.get("host", ""))),
                int(sntp.get("port", 123)),
            )
            service.probe = functools.partial(sntp_probe, sntp_address)
            self._services.append(service)

        coap = self._section(
            services,
            "coap_server",
            common | {"directory", "dtls", "max_parallel_downloads"},
        )
        self._firmware: FirmwareController | None = None
        if coap.get("enabled", True):
            directory = path(coap, "coap_server", "directory")
            if not directory.exists():
                print(f"[controller] creating CoAP directory {directory}")
                directory.mkdir(parents=True)
            extra = [str(directory)]
            dtls = bool(coap.get("dtls", False))
            if dtls:
                # The `coap_download` RPC requires DTLS, with keys derived from the same
                # cloud key as gateway_udp, and device keys queried through it
                if self._gateway is None:
                    raise ConfigError(
                        "'coap_server.dtls' requires the gateway_udp service"
                    )
                extra += [
                    "--key",
                    str(path(gw, "gateway_udp", "key")),
                    "--gateway-port",
                    str(server_port),
                ]
            service = Service(
                "coap_server",
                infuse("coap_server", coap, extra),
                base,
                coap.get("restart", True),
            )
            coap_address = (
                probe_address(str(coap.get("host", ""))),
                int(coap.get("port", 5684 if dtls else 5683)),
            )
            service.probe = functools.partial(coap_probe, coap_address)
            self._services.append(service)
            # Firmware updates from the release diffs in the CoAP directory
            max_parallel = coap.get(
                "max_parallel_downloads", FirmwareController.DEFAULT_MAX_PARALLEL
            )
            if (
                not isinstance(max_parallel, int)
                or isinstance(max_parallel, bool)
                or max_parallel < 1
            ):
                raise ConfigError(
                    "'services.coap_server.max_parallel_downloads' must be a positive integer"
                )
            if self._gateway is not None:
                unavailable = None
                if not dtls:
                    unavailable = "Firmware updates require 'services.coap_server.dtls'"
                elif self.address is None:
                    unavailable = (
                        "Firmware updates require 'address' in the configuration"
                    )
                self._firmware = FirmwareController(
                    self._gateway,
                    directory,
                    None if self.address is None else (self.address, coap_address[1]),
                    unavailable,
                    max_parallel,
                )

        iperf = self._section(services, "iperf_server", common)
        if iperf.get("enabled", True):
            argv = infuse("iperf_server", iperf, [])
            service = Service("iperf_server", argv, base, iperf.get("restart", True))
            iperf_address = (
                probe_address(str(iperf.get("host", ""))),
                int(iperf.get("port", 5001)),
            )
            service.probe = functools.partial(
                iperf_probe, iperf_address, "--tcp-only" not in argv
            )
            self._services.append(service)

        # Throughput tests to the iperf server, started from the webpage
        self._zperf: ZperfRunner | None = None
        if self._gateway is not None:
            self._zperf = ZperfRunner(
                self._gateway.mux, self.address, int(iperf.get("port", 5001))
            )

    def _load_router(self, config: dict) -> RouterMonitor | None:
        """HaLow router, monitored over SSH when an address is configured"""
        router = self._section(
            config, "router", {"address", "user", "port", "alert_oui"}
        )
        address = router.get("address")
        if not address:
            return None
        user = str(router.get("user", "root"))
        try:
            port = int(router.get("port", 22))
        except (TypeError, ValueError) as e:
            raise ConfigError("'router.port' must be an integer") from e
        if not 0 < port < 65536:
            raise ConfigError("'router.port' must be between 1 and 65535")
        # Must match CONFIG_MONITOR_PIXEL_BEACON_VENDOR_OUI in the firmware
        try:
            oui = int(str(router.get("alert_oui", 0x4D4D42)), 0)
        except ValueError as e:
            raise ConfigError("'router.alert_oui' must be an integer") from e
        if not 0 <= oui <= 0xFFFFFF:
            raise ConfigError("'router.alert_oui' must be a 24-bit value")
        return RouterMonitor(str(address), user, port, oui)

    def _load_release(self, config: dict, base: pathlib.Path) -> dict[str, Any]:
        """Firmware release options, not used by the controller itself.

        Validated here so that release builds can rely on them.
        """
        section = self._section(config, "release", {"signing_key", "region", "wifi"})
        wifi = self._section(section, "wifi", {"ssid", "psk"})
        release: dict[str, Any] = {
            "signing_key": None,
            "region": str(section.get("region", "AU")).upper(),
            "wifi_ssid": str(wifi.get("ssid") or ""),
            "wifi_psk": str(wifi.get("psk") or ""),
        }
        if "signing_key" in section:
            key = (base / str(section["signing_key"])).resolve()
            if not key.is_file():
                raise ConfigError(f"'release.signing_key' not found: {key}")
            release["signing_key"] = key
        if len(release["region"]) != 2 or not release["region"].isalpha():
            raise ConfigError("'release.region' must be a two letter country code")
        if len(release["wifi_ssid"].encode()) > 32:
            raise ConfigError("'release.wifi.ssid' must be at most 32 bytes")
        if release["wifi_psk"] and not 8 <= len(release["wifi_psk"]) <= 63:
            raise ConfigError("'release.wifi.psk' must be 8 to 63 characters")
        if release["wifi_psk"] and not release["wifi_ssid"]:
            raise ConfigError("'release.wifi.psk' requires 'release.wifi.ssid'")
        return release

    def _load_leds(self, config: dict) -> dict[str, Any]:
        """LED mode options, the timing options match `game_of_life.py`"""
        section = self._section(
            config,
            "leds",
            {
                "mode",
                "period",
                "lead",
                "density",
                "wrap",
                "colour",
                "frame_period",
                "frame_lead",
                "ack_request",
            },
        )
        try:
            cfg = {
                "mode": str(section.get("mode", "ack")),
                "period": float(section.get("period", 2.0)),
                "lead": float(section.get("lead", 1.0)),
                # A device holds a single scheduled LED state, so the lead must be shorter
                # than the period for frames not to overwrite each other
                # Animations (Paddle Ball and Wave)
                "frame_period": float(section.get("frame_period", 0.5)),
                "frame_lead": float(section.get("frame_lead", 0.35)),
                "density": float(section.get("density", 0.35)),
                "wrap": bool(section.get("wrap", True)),
                "ack_request": bool(section.get("ack_request", True)),
                "colour": bytes.fromhex(
                    str(section.get("colour", "00ff00")).removeprefix("#")
                ),
            }
        except ValueError as e:
            raise ConfigError(f"Invalid 'leds' option: {e}") from e
        if cfg["mode"] not in LedController.MODES:
            raise ConfigError(
                f"'leds.mode' must be one of: {', '.join(LedController.MODES)}"
            )
        for prefix in ("", "frame_"):
            if not 0 < cfg[f"{prefix}lead"] < cfg[f"{prefix}period"]:
                raise ConfigError(
                    f"'leds.{prefix}lead' must be positive and less than "
                    f"'leds.{prefix}period'"
                )
        game = LedController.GAMES.get(cfg["mode"])
        if game is not None and not game.supported(self._layout):
            raise ConfigError(
                f"{LedController.MODES[cfg['mode']]} requires a layout of at least "
                f"{game.MIN_COLS} columns and {game.MIN_ROWS} rows"
            )
        if len(cfg["colour"]) != 3:
            raise ConfigError("'leds.colour' must be an RRGGBB hex colour")
        return cfg

    def _load_layout(self, config: dict, base: pathlib.Path) -> Any:
        """Device layout, with the same options and defaults as `led_grid.py`"""
        section = self._section(config, "layout", {"file", "rows", "cols", "base_id"})
        if "file" in section and len(section) > 1:
            raise ConfigError(
                "'layout.file' cannot be combined with 'rows', 'cols' or 'base_id'"
            )
        layout_cls = import_led_layout().Layout
        try:
            if "file" in section:
                return layout_cls.load(base / str(section["file"]))
            base_id = section.get("base_id", 0x01000000)
            return layout_cls.sequential(
                int(section.get("cols", 4)),
                int(section.get("rows", 4)),
                base_id if isinstance(base_id, int) else int(str(base_id), 0),
            )
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise ConfigError(f"Invalid layout: {e}") from e

    def _supervise(self):
        while not self._stop.wait(0.25):
            for service in self._services:
                service.supervise(stopping=False)

    def _probe(self, service: Service):
        while not self._stop.wait(Service.PROBE_INTERVAL_S):
            service.run_probe()

    @web.middleware
    async def _auth_middleware(self, request, handler):
        """Require the configured username and password on every request"""
        if self._web_auth is not None and not self._authorized(request):
            raise web.HTTPUnauthorized(
                text="Authentication required",
                headers={"WWW-Authenticate": 'Basic realm="Demo controller"'},
            )
        return await handler(request)

    def _authorized(self, request) -> bool:
        assert self._web_auth is not None
        scheme, _, encoded = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            username, sep, password = base64.b64decode(
                encoded, validate=True
            ).partition(b":")
        except binascii.Error:
            return False
        # Both are compared, whatever the result of the first, so that the response time
        # doesn't reveal whether the username was correct
        user_ok = hmac.compare_digest(username, self._web_auth[0])
        password_ok = hmac.compare_digest(password, self._web_auth[1])
        return bool(sep) and user_ok and password_ok

    async def _handle_index(self, _request):
        page = (
            pathlib.Path(__file__).parent / "demo_controller" / "index.html"
        ).read_text(encoding="utf-8")
        page = page.replace("{{title}}", html.escape(self._web_title))
        return web.Response(text=page, content_type="text/html")

    async def _handle_event_logo(self, _request):
        if self._event_logo is None:
            raise web.HTTPNotFound(text="No event logo configured")
        return web.FileResponse(self._event_logo)

    async def _handle_status(self, _request):
        return web.json_response(
            {
                "services": [s.status() for s in self._services]
                + ([] if self._router is None else [self._router.status()]),
                "leds": None if self._leds is None else self._leds.status(),
                "ack_request": None if self._acks is None else self._acks.status(),
                "firmware": None if self._firmware is None else self._firmware.status(),
                "alert": self._router is not None,
            }
        )

    async def _handle_alert(self, _request):
        if self._router is None:
            raise web.HTTPConflict(text="Alerts require 'router.address'")
        # SSH commands block, keep them off the event loop
        loop = asyncio.get_running_loop()
        ok, line = await loop.run_in_executor(None, self._router.alert)
        if not ok:
            raise web.HTTPBadGateway(text=line or "Failed to update the router beacons")
        return web.json_response({"detail": line})

    async def _handle_zperf(self, request):
        if self._zperf is None:
            raise web.HTTPConflict(
                text="Throughput tests require the gateway_udp service"
            )
        if request.method == "POST":
            try:
                body = await request.json()
                self._zperf.start(int(str(body["id"]), 0), body.get("options", {}))
            except RuntimeError as e:
                raise web.HTTPConflict(text=str(e)) from e
            except (ValueError, KeyError, TypeError) as e:
                raise web.HTTPBadRequest(text=str(e)) from e
        return web.json_response(self._zperf.state())

    async def _handle_zperf_reset(self, _request):
        if self._zperf is None:
            raise web.HTTPConflict(
                text="Throughput tests require the gateway_udp service"
            )
        self._zperf.reset()
        return web.json_response(self._zperf.state())

    async def _handle_paddle(self, request):
        if self._leds is None:
            raise web.HTTPConflict(text="LED control requires the gateway_udp service")
        if request.method == "GET":
            return web.json_response(self._leds.paddle_state())
        try:
            body = await request.json()
            self._leds.paddle_move(str(body["player"]), int(body["move"]))
        except RuntimeError as e:
            raise web.HTTPConflict(text=str(e)) from e
        except (ValueError, KeyError, TypeError) as e:
            raise web.HTTPBadRequest(text=str(e)) from e
        return web.json_response(self._leds.paddle_state())

    async def _handle_snake(self, request):
        if self._leds is None:
            raise web.HTTPConflict(text="LED control requires the gateway_udp service")
        if request.method == "POST":
            try:
                body = await request.json()
                self._leds.snake_turn(str(body["direction"]))
            except RuntimeError as e:
                raise web.HTTPConflict(text=str(e)) from e
            except (ValueError, KeyError, TypeError) as e:
                raise web.HTTPBadRequest(text=str(e)) from e
        return web.json_response(self._leds.snake_state())

    async def _handle_leds(self, request):
        if self._leds is None:
            raise web.HTTPConflict(text="LED control requires the gateway_udp service")
        try:
            body = await request.json()
            self._leds.set_mode(str(body["mode"]))
        except (ValueError, KeyError, TypeError) as e:
            raise web.HTTPBadRequest(text=str(e)) from e
        return web.json_response(self._leds.status())

    async def _handle_ack_request(self, request):
        if self._acks is None:
            raise web.HTTPConflict(
                text="Acknowledgment control requires the gateway_udp service"
            )
        try:
            body = await request.json()
            enabled = body["enabled"]
            if not isinstance(enabled, bool):
                raise TypeError("'enabled' must be a boolean")
            self._acks.set_enabled(enabled)
        except (ValueError, KeyError, TypeError) as e:
            raise web.HTTPBadRequest(text=str(e)) from e
        return web.json_response(self._acks.status())

    async def _handle_firmware(self, request):
        if self._firmware is None:
            raise web.HTTPConflict(
                text="Firmware updates require the gateway_udp and coap_server services"
            )
        try:
            body = await request.json()
            target = body["target"]
            self._firmware.set_target(None if target is None else str(target))
        except RuntimeError as e:
            raise web.HTTPConflict(text=str(e)) from e
        except (ValueError, KeyError, TypeError) as e:
            raise web.HTTPBadRequest(text=str(e)) from e
        return web.json_response(self._firmware.status())

    async def _handle_layout(self, _request):
        states, build_slots = (
            self._gateway.device_states() if self._gateway is not None else ({}, {})
        )
        updates = {} if self._firmware is None else self._firmware.device_updates()
        for infuse_id, update in updates.items():
            if infuse_id in states:
                states[infuse_id]["update"] = update
        devices = []
        for d in self._layout.devices:
            # None for a layout entry given by a MAC address that hasn't been seen yet
            device_id = self._layout.device_id(d)
            entry = {
                "id": None if device_id is None else f"{device_id:#x}",
                "x": d.x,
                "y": d.y,
                **states.get(device_id, {}),
            }
            if entry.get("mac") is None and d.mac is not None:
                entry["mac"] = d.mac
            devices.append(entry)
        unknown = [
            {"id": f"{i:#x}", **state}
            for i, state in sorted(states.items())
            if i not in self._layout
        ]
        return web.json_response(
            {
                "cols": self._layout.cols,
                "rows": self._layout.rows,
                "active_timeout_s": GatewayMonitor.DEVICE_ACTIVE_S,
                "build_colours": build_slots,
                "devices": devices,
                "unknown_devices": unknown,
            }
        )

    def run(self):
        threads = [
            threading.Thread(target=self._supervise, name="supervisor", daemon=True)
        ]
        threads += [
            threading.Thread(
                target=self._probe, args=(s,), name=f"{s.name}-probe", daemon=True
            )
            for s in self._services
        ]
        if self._gateway is not None:
            threads.append(
                threading.Thread(
                    target=self._gateway.listen, args=(self._stop,), daemon=True
                )
            )
            threads.append(
                threading.Thread(
                    target=self._gateway.resolve_macs, args=(self._stop,), daemon=True
                )
            )
        if self._leds is not None:
            threads.append(
                threading.Thread(target=self._leds.run, name="leds", daemon=True)
            )
        if self._acks is not None:
            threads.append(
                threading.Thread(target=self._acks.run, name="acks", daemon=True)
            )
        if self._firmware is not None:
            threads.append(
                threading.Thread(
                    target=self._firmware.run, name="firmware", daemon=True
                )
            )
        if self._router is not None:
            threads.append(
                threading.Thread(
                    target=self._router.run,
                    args=(self._stop,),
                    name="router-probe",
                    daemon=True,
                )
            )
        self._threads = threads
        for thread in threads:
            thread.start()

        app = web.Application(middlewares=[self._auth_middleware])
        app.router.add_get("/", self._handle_index)
        app.router.add_static(
            "/branding", pathlib.Path(__file__).parent / "demo_controller" / "branding"
        )
        app.router.add_get("/event-logo", self._handle_event_logo)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_get("/api/layout", self._handle_layout)
        app.router.add_post("/api/leds", self._handle_leds)
        app.router.add_post("/api/ack_request", self._handle_ack_request)
        app.router.add_post("/api/firmware", self._handle_firmware)
        app.router.add_get("/api/paddle", self._handle_paddle)
        app.router.add_get("/api/zperf", self._handle_zperf)
        app.router.add_post("/api/zperf", self._handle_zperf)
        app.router.add_post("/api/zperf/reset", self._handle_zperf_reset)
        app.router.add_post("/api/paddle", self._handle_paddle)
        app.router.add_get("/api/snake", self._handle_snake)
        app.router.add_post("/api/snake", self._handle_snake)
        app.router.add_post("/api/alert", self._handle_alert)
        by_mac = sum(1 for d in self._layout.devices if d.id is None)
        print(
            f"[controller] layout: {self._layout.cols}x{self._layout.rows}, "
            f"{len(self._layout)} devices"
            + (f", {by_mac} by MAC address" if by_mac else "")
        )
        print(f"[controller] status page on http://{self._web_host}:{self._web_port}")
        if self._web_auth is None:
            print(
                "[controller] warning: no 'web.username' and 'web.password', anyone who "
                "can reach the status page can control the devices"
            )
        web.run_app(app, host=self._web_host, port=self._web_port, print=None)

    def close(self):
        self._stop.set()
        if self._leds is not None:
            self._leds.stop()
        if self._acks is not None:
            self._acks.stop()
        if self._firmware is not None:
            self._firmware.stop()
        # Ctrl+C again skips restoring the LEDs, and once more kills the services, but the
        # services are always stopped, as they run in their own process groups
        try:
            for thread in self._threads:
                thread.join(
                    2.0
                    + (LedController.INFLIGHT_WAIT_S if thread.name == "leds" else 0)
                )
            # Before stopping the gateway, which is needed to reach the devices
            if self._leds is not None:
                self._leds.close()
            if self._acks is not None:
                self._acks.close()
        except KeyboardInterrupt:
            print(
                "[controller] interrupted, LED mode and acknowledgment requests not restored"
            )
        if self._zperf is not None:
            self._zperf.close()
        if self._router is not None:
            self._router.close()
        kill = False
        for service in self._services:
            print(f"[controller] stopping {service.name}")
            try:
                service.stop(kill=kill)
            except KeyboardInterrupt:
                print("[controller] interrupted, killing services")
                kill = True
                service.stop(kill=True)
            service.supervise(stopping=True)
        if self._gateway is not None:
            self._gateway.close()
