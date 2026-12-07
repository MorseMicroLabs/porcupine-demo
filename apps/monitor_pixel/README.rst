Monitor Pixel
#############

A single "pixel" of a local Infuse-IoT demo. The device connects to an ePacket UDP server
running on the local network, using a custom "cloud" public key instead of the hosted
Infuse-IoT cloud key, and reports the state of that connection on an RGB LED.

The application uses the task runner to send ``TDF_ANNOUNCE_V2``, ``TDF_SOC_TEMPERATURE`` and
network connection (``TDF_WIFI_STATUS`` on WiFi boards) packets to the server every 5 seconds.
The SoC die temperature is measured every 15 seconds. A ``TDF_ANNOUNCE_V2`` is also sent as soon
as the UDP interface first connects after boot, so that the server sees the device without
waiting for the next periodic report.

Supported boards
****************

``native_sim``
   Runs on the host, with networking through the host's own sockets. The RGB LED is emulated
   and printed to stdout, allowing a grid of instances to be displayed without hardware. The
   die temperature sensor is emulated (``src/die_temp_sim.c``), drifting randomly around 35 °C.

``mmecs03``
   Morse Micro MMECS03 demonstration board (Porcupine), connecting to the server over WiFi
   HaLow. The red, green and blue status LEDs are combined into a single RGB LED
   (``leds-group-multicolor``).

Cloud configuration
*******************

``cloud_config.yaml`` is set through :kconfig:option:`CONFIG_INFUSE_SECURITY_CLOUD_CONFIG_FILE`
and contains:

* The X25519 public key that the device uses to derive its device key. The matching private
  key is in ``cloud_private_key.pem``, so that the local server can derive the same device key
  and decrypt packets.
* The server endpoint, ``127.0.0.1:3001``.

The endpoint is only reachable from ``native_sim``. For ``mmecs03``, create a copy of the file
with ``url`` set to the address of the machine running the server on the HaLow network, and
provide it at build time (see below).

.. warning::

   The private key is published in this repository and provides no security. Use it
   only for local testing.

RGB LED
*******

By default, every TDF packet requests an acknowledgment from the server
(:kconfig:option:`CONFIG_EPACKET_INTERFACE_UDP_DETECT_UNACKNOWLEDGED`), and the LED blinks for
200 ms with the result: green if the server acknowledged the packet, red if the packet could
not be sent or no acknowledgment arrived in time (250 ms on ``native_sim``, 2 seconds on
``mmecs03``). Without acknowledgment requests (see below), the LED blinks green as soon as the
packet is sent, and red only if it could not be sent.

On boot, the LED cycles through red, green, blue, yellow, cyan and magenta. The sequence runs
after the network has been brought up, so that it does not delay the first connection. Packet
results and the ``led_set`` RPC do not change the LED until the sequence completes. While
network connectivity is down, the LED pulses red once a second.

Flashing is controlled by the application state ``128`` (``APP_STATE_LED_FLASH``), which is set
on boot. It can be cleared, set, or set for a limited time with the ``infuse_states_update`` RPC:

.. code-block:: bash

   infuse rpc --id <device ID> infuse_states_update --state 128 --clear
   infuse rpc --id <device ID> infuse_states_update --state 128 --set
   infuse rpc --id <device ID> infuse_states_update --state 128 --timeout 30

Acknowledgments are requested regardless of ``APP_STATE_LED_FLASH``, so failed packets are still logged
while flashing is disabled.

Acknowledgment requests are controlled by the application state ``129``
(``APP_STATE_ACK_REQUEST``), which is also set on boot. Clearing it roughly halves the airtime used by
the reports, as the server no longer responds to each packet, at the cost of no longer
detecting lost packets:

.. code-block:: bash

   infuse rpc --id <device ID> infuse_states_update --state 129 --clear

The LED is available on the ``rgb-led`` alias on both boards, so it can also be controlled with
the ``led_set`` RPC.

Beacon alerts
*************

On ``mmecs03``, the HaLow access point can alert every connected device at once by adding a
Vendor Specific Information Element to its beacons. Devices filter beacons for IEs with the OUI
:kconfig:option:`CONFIG_MONITOR_PIXEL_BEACON_VENDOR_OUI` (``4D4D42`` by default). The filter is
enabled by :kconfig:option:`CONFIG_MONITOR_PIXEL_BEACON_VENDOR_IE`, and is installed each time
the network connects.

Whenever the payload of the IE (the bytes after the OUI, up to 32) changes, the device logs the
payload and holds the LED red for 1 second. An alert takes priority over all other LED outputs:
packet result blinks and the disconnected pulse are suppressed, and the ``led_set`` RPC is
overridden. Requests received during the alert are still accepted, and the state of the most
recent ``led_set`` pattern is restored when the alert ends. A new alert during the hold restarts
the 1 second period.

On a Morse Micro access point, the IE is controlled with ``morse_cli``:

.. code-block:: bash

   morse_cli vendor_ie -c -b && morse_cli vendor_ie -a 4D4D42AA01 -b

``vendor_ie -a`` adds an IE without removing existing ones, and devices only look at the first IE
with a matching OUI, so always clear the IEs (``-c``) before adding a new payload. Removing the IE
does not generate an alert, as devices are only notified of beacons that contain it. To trigger an
alert, change the payload instead, for example by incrementing a counter byte.

Beacon IEs are only carried in long beacons, so the alert latency depends on the access point's
beacon interval. The first beacon received with the IE after boot also generates an alert.

Local tools
***********

The devices are run from a local server and services, provided by the tools in
``porcupine-demo/scripts/tools``. See ``porcupine-demo/scripts/tools/README.rst`` for how to run
them, including the ``demo_controller`` webpage for monitoring and controlling a grid of devices.

Time synchronisation
********************

Device time is synchronised over SNTP, from ``time.cloudflare.com`` by default
(:kconfig:option:`CONFIG_SNTP_AUTO_DEFAULT_SERVER`). On networks without reliable internet
access, point the device at a local server (such as the ``sntp_server`` tool) either at build
time with ``-DCONFIG_SNTP_AUTO_DEFAULT_SERVER=\"<server IP>\"``, or at runtime through the
``ntp_server_url`` KV key (ID 30):

.. code-block:: bash

   infuse rpc --id <device ID> kv_write --key 30 --string <server IP>

The server port is set by :kconfig:option:`CONFIG_SNTP_AUTO_SERVER_PORT` (123 by default).

Throughput testing
******************

The application includes the Zephyr ``zperf`` client, so the network throughput of a device can
be measured with the ``zperf_upload`` RPC, uploading to an iperf 2 server (such as the
``iperf_server`` tool):

.. code-block:: bash

   infuse rpc --id <device ID> zperf_upload --address <server IP> --udp --rate-kbps 1000
   infuse rpc --id <device ID> zperf_upload --address <server IP> --tcp

native_sim
**********

.. code-block:: bash

   west build -b native_sim porcupine-demo/apps/monitor_pixel
   west build -t run

The emulated LED is printed to stdout on every change as a machine-readable line:

.. code-block:: none

   @LED rgb-led 0 0 255 0

Each run is an independent device, so multiple instances can run at the same time:

* The simulated flash is kept in RAM and the entropy source is randomly seeded
  (``-flash_in_ram -seed-random``, set through
  :kconfig:option:`CONFIG_NATIVE_EXTRA_CMDLINE_ARGS`), so each run boots with erased flash and
  generates a unique device key. To persist state across runs, build with
  ``CONFIG_NATIVE_EXTRA_CMDLINE_ARGS=""`` and run with ``-flash=<path>``.
* The device ID is randomised on boot (:kconfig:option:`CONFIG_INFUSE_POSIX_RANDOM_DEVICE_ID`),
  in the range ``0x01000000`` to ``0x01FFFFFF``. A fixed ID can be provided instead with
  ``-infuse_id=<id>``.
* The UDP socket is bound to an ephemeral local port
  (:kconfig:option:`CONFIG_EPACKET_INTERFACE_UDP_LOCAL_PORT` set to 0), instead of the default
  port 6200.
* There is no WiFi interface, so a WiFi MAC address derived from the device ID is written to the
  ``WIFI_MAC`` KV key on boot (:kconfig:option:`CONFIG_MONITOR_PIXEL_SPOOF_WIFI_MAC`): ``02``
  followed by the lower 40 bits of the ID, for example ``02:00:01:00:00:05`` for
  ``0x01000005``. The demo tools label and place instances by MAC address in the same way as
  physical boards.

Firmware updates with the ``coap_download`` RPC (``--dfu``) are simulated: the image is written
to the second slot of the simulated flash (up to 420 KiB) and validated against the download
CRC, and the upgrade is requested as for MCUboot. There is no bootloader, and reboots are not
supported (no retained memory for :kconfig:option:`CONFIG_INFUSE_REBOOT`), so the application
logs that it cannot reboot and keeps running the same image. Any file can be used as the image.

``infuse-sdk/scripts/led_grid/led_grid.py`` runs multiple instances at once, each with a fixed
device ID, and displays their LEDs in a grid. Start the local server (``gateway_udp``) first:

.. code-block:: bash

   python3 infuse-sdk/scripts/led_grid/led_grid.py \
      --exe build/native_sim/monitor_pixel/zephyr/zephyr.exe --rows 4 --cols 4

Instance ``n`` (counting row by row from the top left) uses device ID ``--base-id + n``
(``0x01000000`` by default). Alternatively, ``--layout`` takes a layout file mapping device IDs
to grid positions (see ``infuse-sdk/scripts/led_grid/led_layout.py``). The same file can describe
a grid of ``mmecs03`` boards, allowing control scripts to address devices by position in both
cases.

mmecs03
*******

The application is built with sysbuild, which includes MCUboot. The server endpoint must be
provided through a cloud configuration file reachable from the board, and the HaLow network
through :kconfig:option:`CONFIG_MONITOR_PIXEL_WIFI_SSID` and
:kconfig:option:`CONFIG_MONITOR_PIXEL_WIFI_PSK`:

.. code-block:: bash

   west build -b mmecs03 --sysbuild porcupine-demo/apps/monitor_pixel -- \
      -DCONFIG_INFUSE_SECURITY_CLOUD_CONFIG_FILE=\"/path/to/cloud_config_lan.yaml\" \
      -DCONFIG_MONITOR_PIXEL_WIFI_SSID=\"<SSID>\" \
      -DCONFIG_MONITOR_PIXEL_WIFI_PSK=\"<PSK>\"
   west flash

The network is written to the KV store on boot, and the board connects to it automatically.
If :kconfig:option:`CONFIG_MONITOR_PIXEL_WIFI_SSID` is empty, the network already in the KV store
is used. An empty :kconfig:option:`CONFIG_MONITOR_PIXEL_WIFI_PSK` connects to an open network.

The WiFi HaLow regulatory domain defaults to ``AU`` in the application ``Kconfig``
(:kconfig:option:`CONFIG_WIFI_MORSEMICRO_REGION`).
