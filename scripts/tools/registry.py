#!/usr/bin/env python3

"""Porcupine-demo Infuse-IoT tool registry."""

from infuse_iot.tools.registry import ToolSpec

TOOLS = (
    ToolSpec(
        name="coap_server",
        help="Run a local CoAP file server",
        description="Serve files from a local directory over CoAP (UDP or DTLS PSK, block-wise GET)",
        module="coap_server",
    ),
    ToolSpec(
        name="demo_controller",
        help="Run and monitor the demo services",
        description="Start gateway_udp, sntp_server, coap_server and iperf_server from a YAML configuration, "
        "monitor their liveness and serve a status webpage",
        module="demo_controller",
    ),
    ToolSpec(
        name="iperf_server",
        help="Run a local iperf server",
        description="Receive Zephyr zperf (iperf 2) uploads over UDP and TCP, and report throughput",
        module="iperf_server",
    ),
    ToolSpec(
        name="sntp_server",
        help="Run a local SNTP server",
        description="Serve the local system time over SNTP, for devices without reliable internet access",
        module="sntp_server",
    ),
)
