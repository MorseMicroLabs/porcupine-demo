# Demo configuration

How to configure the demo with a YAML file such as `scripts/demo/demo.yaml`. The same file is
used by two tools:

* `infuse demo_controller` starts the demo services and serves the status webpage.
* `scripts/demo/demo_build.py` builds the `monitor_pixel` releases that run on the devices.

Some settings have to match between the firmware on the devices and the services on this
machine. They are marked **firmware** below. After changing one of them, rebuild the releases
and update the devices (see [Rebuilding the firmware](#rebuilding-the-firmware)).

## Creating a local copy

`demo.yaml` is the example configuration that is checked in. Copy it, rather than editing it
in place, and keep the copy in the same directory:

```bash
cd porcupine-demo/scripts/demo
cp demo.yaml local.yaml
```

Relative paths in the file are resolved from the directory that contains the file, not from
the current directory. A copy in another directory breaks paths such as
`../../apps/monitor_pixel/cloud_private_key.pem`. Absolute paths work from anywhere.

Then pass the copy to both tools:

```bash
infuse demo_controller porcupine-demo/scripts/demo/local.yaml
python3 porcupine-demo/scripts/demo/demo_build.py porcupine-demo/scripts/demo/local.yaml
```

The file is checked when either tool starts. An unknown key (often a typo), a missing required
value or a value out of range stops the tool with an error that names the setting.

## `address` (firmware)

```yaml
address: 192.168.20.8
```

The IPv4 address of this machine on the device network, which for `mmecs03` boards is the WiFi
HaLow network. It is the address that devices use to reach the services. It is not the address
that the services listen on, so `0.0.0.0` is rejected.

* `demo_build.py` requires it. It builds the address into the firmware as the cloud server
  (for `gateway_udp`) and the SNTP server.
* The webpage requires it for throughput tests, to tell devices where `iperf_server` is.

Find the address with `ip -4 addr`, on the interface that is connected to the device network.
Give this machine a static address or a DHCP reservation, because the devices only know the
address that they were built with.

## `router`

```yaml
router:
  address: 192.168.20.1
  # user: root
  # port: 22
  # alert_oui: 0x4D4D42
```

The HaLow router (access point) that the devices connect to. When `address` is set,
`demo_controller` runs `uptime` on the router over SSH every 10 seconds, and shows the result
as the `halow_router` block on the **Service Status** tab. It also enables the **Alert** button
in the top bar of the webpage. Leave `address` empty to skip both.

* **`address`**: the IP address or hostname of the router, as reachable from this machine.
* **`user`** (default `root`) and **`port`** (default 22): the SSH login.
* **`alert_oui`** (**firmware**, default `0x4D4D42`): the OUI of the beacon IE that the
  **Alert** button adds. It must match `CONFIG_MONITOR_PIXEL_BEACON_VENDOR_OUI` in the
  firmware, or the devices ignore the alert.

The **Alert** button replaces the router's beacon vendor IEs with one that carries a new
payload, with `morse_cli vendor_ie`. Every device holds its LED red for 1 second when it sees
the payload change. The IE is removed 10 seconds later, and when the controller stops, so that
devices that boot afterwards do not alert. The router must be a Morse Micro access point with
`morse_cli`.

The controller cannot answer prompts, so SSH must work without one. Install the public key of
this machine on the router, and connect once by hand (`ssh root@<address>`) to accept its
host key. Until then the block is reported as unresponsive, with the SSH error as its output.

## `web`

```yaml
web:
  # host: 0.0.0.0
  # port: 8080
  # title: WiFi HaLow
  # event_logo: /path/to/ceslogo_white_rgb.png
  # username: demo
  # password: change-me
```

The address and TCP port of the status webpage. By default it listens on every interface, on
port 8080.

`username` and `password` protect the webpage and its API with HTTP Basic authentication: the
browser asks for them once, and then sends them with every request. Set both or neither.
Without them, anyone who can reach the webpage can change the firmware and LED mode of the
devices and send alerts, so set them whenever the controller is reachable from a network other
than the demo network. The page is served over plain HTTP, so anyone who can see the traffic
between the browser and the controller can read the password: use one that isn't used anywhere
else.

`title` is the text in the top bar of the webpage and in the browser tab, `WiFi HaLow` by
default.

`event_logo` is an optional image (PNG, SVG or JPEG) shown on the right of the top bar, such as
the logo of the event that the demo is shown at. Relative paths are resolved from the directory
of the configuration file. The webpage has a dark background, so use a white or light version
of the logo. Event logos are not distributed with the repository, so point this at your own
copy. A missing file stops the controller with an error.

## `layout`

Where the devices are, so that the webpage and the LED modes can address them by grid position.
Use one of two forms:

* A sequential grid. Device IDs start at `base_id` and increase by one along each row, then
  continue on the next row:

  ```yaml
  layout:
    rows: 4
    cols: 4
    base_id: 0x01000000
  ```

  The defaults are 4 x 4 from `0x01000000`.

* A layout file, for grids with gaps, with IDs that are not sequential, or with devices given
  by their WiFi MAC address. The path is relative to the configuration file. `file` cannot be
  combined with `rows`, `cols` or `base_id`:

  ```yaml
  layout:
    file: grid.json
  ```

  Each device in the file has a position, and either an Infuse ID or a MAC address:

  ```json
  {
    "cols": 18,
    "rows": 6,
    "devices": [
      {"mac": "02:00:5e:10:00:01", "x": 0, "y": 0},
      {"id": "0x1000017", "x": 1, "y": 0}
    ]
  }
  ```

  MAC addresses are usually what is known about each physical board. The controller reads the
  MAC address of each device that connects (the `WIFI_MAC` KV key), and places the device in
  the cell with that address. Until then, the cell shows its MAC address with no data.
  `native_sim` devices store a MAC address derived from their ID: `02` followed by the lower
  40 bits of the ID, so `0x01000005` is `02:00:01:00:00:05`. `led_grid.py` only accepts IDs, so
  a layout file that is also passed to `led_grid.py` must give devices by ID.

  The format of the file is described in `scripts/tools/led_layout.py`, which can also
  generate a starting file with sequential IDs:

  ```bash
  porcupine-demo/scripts/tools/led_layout.py --rows 6 --cols 18 --base-id 0x1000000 \
      -o porcupine-demo/scripts/demo/grid.json
  ```

Devices that are not in the layout still work, and the webpage lists them separately.

## `leds`

```yaml
leds:
  mode: ack
```

The LED mode when the controller starts. It can be changed later from the webpage.

| Key            | Default  | Description                                                    |
|----------------|----------|----------------------------------------------------------------|
| `mode`         | `ack`    | `ack`, `off`, `life`, `paddle`, `snake` or `wave`              |
| `colour`       | `00ff00` | Colour of lit cells, as an `RRGGBB` hex value                  |
| `period`       | `2.0`    | Seconds per Game of Life generation                            |
| `lead`         | `1.0`    | Seconds before each generation that commands are sent          |
| `density`      | `0.35`   | Fraction of cells that start alive in the Game of Life         |
| `wrap`         | `true`   | The Game of Life board edges wrap around                       |
| `frame_period` | `0.5`    | Seconds per Paddle Ball, Snake and Wave frame                  |
| `frame_lead`   | `0.35`   | Seconds before each frame that commands are sent               |
| `ack_request`  | `true`   | Devices request an acknowledgment for each TDF packet          |

* `ack` blinks each device's LED when the server acknowledges its data. Releases built with
  `CONFIG_MONITOR_PIXEL_LED_BLUE_ACK` (the 1.1.0 demo release) blink blue instead of green.
* `ack_request` is the initial state of the **TDF ACKs** toggle on the webpage. Without
  acknowledgments the server doesn't respond to each report, roughly halving the airtime they
  use, and `ack` blinks when each packet is sent instead.
* `lead` must be greater than zero and less than `period`. The same applies to `frame_lead`
  and `frame_period`. Increase the lead if frames arrive late on a busy network.
* `paddle` needs a layout of at least 4 columns and 4 rows. The paddles and the served ball
  use `colour`, and the ball changes colour each time a paddle returns it.
* `snake` needs a layout of at least 5 columns and 3 rows. The body of the snake uses
  `colour`.

## `release` (firmware)

Only `demo_build.py` uses these settings. `demo_controller` checks them but does not use them.

```yaml
release:
  signing_key: ../../../bootloader/mcuboot/root-rsa-2048.pem
  region: AU
  wifi:
    ssid: ""
    psk: ""
```

| Key           | Description                                                                 |
|---------------|-----------------------------------------------------------------------------|
| `signing_key` | MCUboot key that signs the images. Required by `demo_build.py`              |
| `region`      | WiFi HaLow regulatory domain, as a two letter country code (`CONFIG_WIFI_MORSEMICRO_REGION`) |
| `wifi.ssid`   | HaLow network, at most 32 bytes (`CONFIG_MONITOR_PIXEL_WIFI_SSID`)          |
| `wifi.psk`    | Network password, 8 to 63 characters (`CONFIG_MONITOR_PIXEL_WIFI_PSK`)      |

* **`region`**: set this to the country where the demo runs. It selects the channels and
  transmit power that the radio is allowed to use.
* **`signing_key`**: the bootloader on each device only accepts images signed with the key it
  was built with. Every release, and every diff, must use the same key as the bootloader on
  the device. The default is the MCUboot development key. It is public, so any image signed
  with it is not secure. The release build warns about this.
* **`wifi`**: an empty `ssid` keeps the network that is already stored on the device. Leave
  `psk` empty for an open network. A `psk` without an `ssid` is rejected. The values are
  stored in plain text in the firmware and in the generated files under
  `porcupine-demo/build/demo`, so do not commit a copy of the file with real credentials.

## `services`

The services that `demo_controller` starts. Each service accepts these common keys:

| Key       | Default    | Description                                                     |
|-----------|------------|-----------------------------------------------------------------|
| `enabled` | `true`     | `false` does not start the service                              |
| `restart` | `true`     | `false` does not restart the service when it exits              |
| `host`    | `0.0.0.0`  | Address the service listens on                                  |
| `port`    | per service | Port the service listens on                                    |
| `args`    | `[]`       | Extra command line arguments, as a list of strings              |

When a service crashes repeatedly, the controller waits longer between restarts, up to 30
seconds.

Ports below 1024 need the permission change described in [base_setup.md](base_setup.md). Each
port that is changed here must also be opened in the firewall.

### `gateway_udp` (firmware)

The ePacket UDP server that the devices connect to.

```yaml
gateway_udp:
  key: ../../apps/monitor_pixel/cloud_private_key.pem
  # port: 3001
  # network_id: 0x000000
  # server_port: 8751
```

* **`key`** (required): the X25519 cloud private key. `demo_build.py` builds the matching
  public key into the firmware, and devices only talk to a server that holds this key. If you
  replace the key, rebuild and update every device.
* **`port`** (**firmware**, default 3001): the UDP port that devices send to. It is built into
  the firmware.
* **`network_id`**: leave this unset. `demo_build.py` always uses the default Infuse-IoT
  network key, which matches the default network ID.
* **`server_port`** (default 8751, must be odd): the local port that other tools use to reach
  the gateway. `coap_server` and the controller use the same value automatically. Change it
  only if it conflicts with another program.

### `sntp_server` (firmware)

```yaml
sntp_server:
  port: 1230
```

Serves the time of this machine to the devices. `demo_build.py` builds `address` and this port
into the firmware (`CONFIG_SNTP_AUTO_DEFAULT_SERVER` and `CONFIG_SNTP_AUTO_SERVER_PORT`).
Devices built with a different port cannot synchronise their time. Port 1230 avoids the
permissions that port 123 needs.

If `enabled: false`, `demo_build.py` keeps the firmware default (`time.cloudflare.com:123`).
The devices then need internet access to get the time.

### `coap_server`

```yaml
coap_server:
  directory: files
  dtls: true
  port: 5684
  # max_parallel_downloads: 16
```

Serves files for devices to download with the `coap_download` RPC, including the OTA diffs
that `demo_build.py` creates.

* **`directory`** (required): the folder that is served, relative to the configuration file.
  The folder is created if it does not exist. With the example configuration this is
  `scripts/demo/files`, which git ignores. A device requests a file by its path inside this
  folder.
* **`dtls`**: keep this `true`. The `coap_download` RPC only uses DTLS. DTLS also needs the
  `gateway_udp` service, which provides the keys.
* **`port`**: 5684 with DTLS, or 5683 without DTLS. The port is not built into the firmware.
  Each `coap_download` request names it.
* **`max_parallel_downloads`**: how many devices download a firmware update at once, 16 by
  default. Further devices wait for a download to finish. The diffs are small, but every
  download shares the radio channel with the other devices: lower this if updates fail on a
  busy channel.

### `iperf_server`

```yaml
iperf_server:
  port: 5001
```

Receives throughput tests from the devices over UDP and TCP. The webpage sends tests to
`address` on this port.

## Rebuilding the firmware

After changing a **firmware** setting (`address`, `release`, the `gateway_udp` key or port, or
the `sntp_server` port), rebuild the releases:

```bash
python3 porcupine-demo/scripts/demo/demo_build.py porcupine-demo/scripts/demo/local.yaml
```

The script builds two releases of `apps/monitor_pixel` for `mmecs03/stm32u585xx`:

* 1.0.0
* 1.1.0, which blinks blue on acknowledgements and is built with a different git hash

The releases are written to `porcupine-demo/build/demo`, along with the generated release and
cloud configuration files. The script then creates the OTA diffs between the two releases and
copies them into the `coap_server` directory, as `monitor_pixel-1.0.0-to-1.1.0.bin` and
`monitor_pixel-1.1.0-to-1.0.0.bin`, with a `releases.yaml` index that describes them.

The **Firmware** selector on the Devices tab of the webpage, below the LED modes, reads that index
(it is reloaded whenever `demo_build.py` runs again). Selecting a version updates every active
device that runs the other release, including devices outside the layout: the controller sends each
one the matching diff with the `coap_download` RPC, up to `coap_server.max_parallel_downloads` (16)
devices at a time, and the device applies it and reboots. Failed updates are retried every 30
seconds. **Any** (the default when the controller starts) leaves the devices on their current build.
Device cells show the progress of each update, and devices that run a build without a diff are
marked `no update path`. Updates need `address`, and `dtls: true` on the `coap_server` service.

A diff only applies to the exact image that it was created from. Devices that run firmware
built with older settings need the full release image, flashed with `west release-flash` or
over a debugger, before they can use the diffs. Firmware that points at the wrong `address`
or `gateway_udp` port cannot reach the server, so it cannot be updated over the network.

| Option         | Description                                                              |
|----------------|--------------------------------------------------------------------------|
| `--output`     | Build directory. Must be inside the `porcupine-demo` repository          |
| `--git-hash`   | Git hash for the 1.1.0 release (by default, the bits of HEAD inverted)   |
| `--git-checks` | Run the `release-build` repository checks. Needs clean repositories and access to the git remotes |

Settings that are not built into the firmware (`web`, `layout`, `leds`, the `coap_server`
options and the `iperf_server` port) take effect the next time `demo_controller` starts.

## Checklist for a new site

1. Copy `demo.yaml` to `local.yaml` in the same directory.
2. Set `address` to this machine's address on the HaLow network.
3. Set `release.region` to the country of the demo.
4. Set `release.wifi` to the HaLow network, or leave it empty if the devices already store it.
5. Set `layout` to match the physical grid of devices.
6. Run `demo_build.py`, and flash the 1.0.0 release to every device.
7. Run `infuse demo_controller` with the file. Check that every service shows `running` on the
   webpage, and that the devices appear in the grid.
