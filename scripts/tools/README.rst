Demo Tools
##########

Infuse-IoT CLI tools for running the ``monitor_pixel`` demo on a local network, without relying
on internet access. Register the tools directory with the active profile once:

.. code-block:: bash

   infuse profile configure --name <profile> --custom-tools porcupine-demo/scripts/tools

The tools are then available as ``infuse <tool>``.

Local server
************

The ``gateway_udp`` tool from the Infuse-IoT python tools runs the ePacket UDP server that the
devices connect to. It derives the device keys from ``cloud_private_key.pem``, and exposes the
devices to other tools (e.g. ``infuse rpc``, ``infuse tdf_list``) in the same way as
``infuse gateway``:

.. code-block:: bash

   infuse gateway_udp --key porcupine-demo/apps/monitor_pixel/cloud_private_key.pem
   infuse rpc --id <device ID> application_info

Devices connect to the server directly, so there is no local gateway device and requests for
``--gateway`` are rejected.

sntp_server
***********

Serves the system time of the machine running it over SNTP, for devices on networks without
reliable internet access:

.. code-block:: bash

   infuse sntp_server

The server listens on UDP port 123, which requires elevated permissions on Linux and may
conflict with the Windows Time service on Windows. Use ``--port`` to select another port, and
build the application with a matching :kconfig:option:`CONFIG_SNTP_AUTO_SERVER_PORT`.

iperf_server
************

Receives uploads from the Zephyr ``zperf`` client (iperf 2 protocol) over UDP and TCP on port
5001, and prints the throughput, loss and jitter of each test. For UDP tests, the same statistics
are reported back to the device, so they appear in the RPC response:

.. code-block:: bash

   infuse iperf_server
   infuse rpc --id <device ID> zperf_upload --address <server IP> --udp --rate-kbps 1000
   infuse rpc --id <device ID> zperf_upload --address <server IP> --tcp

coap_server
***********

Serves the files in a local directory over CoAP, with block-wise transfers (RFC 7959). The
resource path is the file path relative to the directory.

The ``coap_download`` RPC always uses DTLS, with a pre-shared key (PSK) that each device derives
from its device key. With ``--key`` (the cloud private key that ``gateway_udp`` uses), the server
only accepts DTLS, on UDP port 5684 by default:

.. code-block:: bash

   infuse coap_server /path/to/files --key porcupine-demo/apps/monitor_pixel/cloud_private_key.pem
   infuse rpc --id <device ID> coap_download --server <server IP> --port 5684 \
      --resource <file> --discard

The server follows the packets received by ``gateway_udp`` (local client port ``8751``, or
``--gateway-port``), and queries the public key of each new device with the ``security_state``
RPC to derive its PSK. A device runs one RPC at a time, so the key must be known before the
download starts: wait for ``Key for <device ID> ready`` after a device first connects. Keys are
queried again when a device reboots, or when a handshake fails. Empty CoAP messages (pings) are
still answered without DTLS, for liveness probes.

Without ``--key``, the server uses plain UDP on port 5683, which is compatible with
``infuse_coap_download`` on a plain UDP socket, but not with the ``coap_download`` RPC. Leave
``--block-size`` at its default of 1024 bytes unless the device requests the same or a
smaller size, as the parallel download backend only accepts a reduced block size before
other blocks are in flight.

demo_controller
***************

Starts ``gateway_udp``, ``sntp_server``, ``coap_server`` and ``iperf_server`` from a YAML
configuration file, restarts them if they exit, and serves a status webpage (port 8080 by
default). ``porcupine-demo/scripts/demo/demo.yaml`` is an example configuration, with paths
relative to the file:

.. code-block:: bash

   infuse demo_controller porcupine-demo/scripts/demo/demo.yaml

Services are reported as ``running`` while they respond to an application-level probe: a comms
check through the ``gateway_udp`` local client interface, an SNTP query, a CoAP ping, and an
iperf statistics request. ``coap_server`` runs over DTLS with ``dtls: true``, using the
``gateway_udp`` key. Service output is printed with a ``[<service>]`` prefix.

The ``layout`` section takes the same device layout as ``led_grid.py``: either a layout file
(``file``), or a sequential grid (``rows``, ``cols`` and ``base_id``, with the same defaults).
Devices in a layout file can also be given by their WiFi MAC address instead of their Infuse ID.
Such a device is placed in its cell once the controller has read its MAC address (see below), and
the cell shows the MAC address with no data until then. The controller follows the ``gateway_udp`` packet notifications to report how many devices in the
layout are active, and which devices outside the layout have been seen.

Devices are labelled by their WiFi MAC address, which is easier to match to the physical boards
than the Infuse ID. The controller reads it from each device with the ``kv_read`` RPC
(``WIFI_MAC``, key 23), retrying failed queries every 30 seconds. ``native_sim`` instances store
a MAC address derived from their Infuse ID, so they are labelled the same way. Devices without
the key are labelled by Infuse ID. The same data is available from
``/api/layout`` and ``/api/status``.

Webpage
=======

The top bar shows the Morse Micro and Embeint logos from ``demo_controller/branding``, and the
logo of the event that the demo is shown at on the right, from ``web.event_logo`` in the
configuration. Event logos are not distributed with the controller.

When ``router.address`` is configured, the **Alert** button in the top bar holds the LED of every
device red for 1 second. The controller adds a vendor IE with a new payload to the beacons of the
HaLow router over SSH (``morse_cli vendor_ie``), and removes it again 10 seconds later. See the
"Beacon alerts" section of the ``monitor_pixel`` README for the device side.

The webpage has seven tabs:

**Devices**
   The layout as a grid, with the firmware version of each device from its announcements. Cells
   are coloured by the git hash of the firmware, so mixed builds (for example during an OTA
   rollout) stand out. Only three colours are used, as more hues are not reliably
   distinguishable when any pair can be adjacent: the first three builds seen keep their colour
   while any device reports them, and further builds are shown in grey. The tab also selects the
   LED mode (see below), and whether the devices request an acknowledgment for each TDF packet
   (**TDF ACKs**, initially ``leds.ack_request``). Turning acknowledgments off roughly halves
   the airtime used by the reports, and the ``ACK`` LED mode then blinks when each packet is
   sent. Devices request acknowledgments again when they reboot, so the controller turns them
   off again, and turns them back on when it exits.

**Temperature**
   The latest SoC temperature reported by each device, coloured on a scale spanning the readings
   of the active devices (at least 10°C wide, so that sensor noise is not exaggerated).

**WiFi**
   The access point (BSSID), channel and signal strength from the latest ``TDF_WIFI_STATUS`` of
   each device, coloured on a fixed RSSI scale from -90 dBm to -30 dBm. The status is only
   reported while connected, so an active device with an old status is flagged.

**Throughput**
   Clicking a device runs a ``zperf_upload`` test on it, with the options in the bar above the
   grid, and shows the result in the grid. Tests on different devices can run in parallel. They
   share the channel, so results note how many tests were running at once. **Reset results**
   clears the results of all devices. Tests always upload to the ``iperf_server`` port, at
   ``address`` in the configuration: the address of this machine on the device network.

**Paddle Ball**
   The court for the ``Paddle Ball`` LED mode.

**Snake**
   The board for the ``Snake`` LED mode.

**Service Status**
   The state of each service. When ``router.address`` is configured, the HaLow router is shown
   as an extra ``halow_router`` block, reported as ``running`` while ``uptime`` succeeds on it
   over SSH (checked every 10 seconds).

LED modes
=========

The LED mode of the devices in the layout is selected on the **Devices** tab, with the initial
mode and timing set in the ``leds`` section of the configuration:

``ACK``
   The application blinks the LED for each TDF packet.

``Off``
   All LEDs are turned off. The application still pulses the LED red while network connectivity
   is down.

``Game of Life``
   Conway's Game of Life, with each device as a cell (as ``game_of_life.py``). The controller
   clears ``APP_STATE_LED_FLASH`` and sets the LEDs with the ``led_set`` RPC, scheduling each
   generation for a fixed time so that all devices change together. Devices must synchronise
   their time with the ``sntp_server`` service, as generation times are based on the clock of
   the machine running the controller.

``Paddle Ball``
   A two player paddle and ball game, played from the **Paddle Ball** tab. The paddles are three
   devices high in the left and right columns, and are moved with the arrow buttons on each side
   of the court, or with :kbd:`W`/:kbd:`S` and :kbd:`↑`/:kbd:`↓`. The ball moves one cell every
   0.5 seconds, bouncing off the top and bottom edges and the paddles, and is served again from
   the centre after a point. The paddles and the served ball are lit in ``leds.colour``, and the
   ball changes colour each time a paddle returns it. Requires a layout of at least 4 columns and
   4 rows. A device holds a single scheduled LED state, so frames are sent only 0.35 seconds
   before they are displayed, and the court on the webpage is that far ahead of the devices.

``Snake``
   A one player snake game, played from the **Snake** tab. The snake moves one cell every 0.5
   seconds and is steered with the direction buttons, the arrow keys or :kbd:`W`/:kbd:`A`/
   :kbd:`S`/:kbd:`D`. Up to two turns pressed within one move are applied on the following
   moves. Each food eaten grows the snake by one cell, and the game ends when it hits the edge
   of the layout or itself: the snake is shown red for 2 seconds, and a new game starts. The
   body is lit in ``leds.colour``, the head in white and the food in red (yellow and magenta if
   ``leds.colour`` is already white or red). Food is only placed on cells with a device, but
   the snake can cross gaps in the layout. Requires a layout of at least 5 columns and 3 rows.

``Wave``
   A sine wave travelling from left to right, one device high in each column, moving one column
   every 0.5 seconds.

Devices that reboot or come online are switched to the current mode. When the controller exits,
it returns the devices it has heard from in the last 10 seconds to ``ACK``, giving up after 3
seconds. Press :kbd:`Ctrl+C` again to skip this, and a third time to kill the services instead of
waiting for them to exit.
