# Bench setup

How to run the demo on a handful of `mmecs03` boards on a desk, to check firmware and
`demo_controller` changes before they go onto the full grid. It covers building and flashing
the boards, writing a small layout for them, a validation checklist, and iterating on firmware
builds of your own.

Complete [base_setup.md](base_setup.md) and [virtual_screen_setup.md](virtual_screen_setup.md)
first. This guide uses the virtual environment (`~/porcupine/.venv`), the west workspace
(`~/porcupine/workspace`) and the `porcupine` profile.
The virtual screen is also the quickest way to check controller changes, before trying them on
hardware.

You also need:

* A WiFi HaLow access point, and this machine connected to the same network (see
  [base_setup.md](base_setup.md), and [wsl_setup.md](wsl_setup.md) for WSL).
* The boards, each with a USB cable to its on-board FTDI adapter (USB ID `0403:6011`), which
  provides the SWD connection and the serial console.

Unless stated otherwise, run the commands from the workspace, with the environment active:

```bash
source ~/porcupine/.venv/bin/activate
cd ~/porcupine/workspace
```

## 1. Toolchain

`mmecs03` firmware needs the ARM compiler from the Zephyr SDK, and its host tools provide
OpenOCD for flashing. Install both with west:

```bash
west sdk install -t arm-zephyr-eabi
```

Remove the `ZEPHYR_TOOLCHAIN_VARIANT=host` line added for `native_sim` (see
[virtual_screen_setup.md](virtual_screen_setup.md)), or override it in the terminal that builds
for the boards. `native_sim` builds pick the host compiler anyway.

```bash
unset ZEPHYR_TOOLCHAIN_VARIANT
```

Allow your user to access the FTDI adapter without root, with the udev rules shipped with
OpenOCD, then unplug and replug the boards:

```bash
sudo cp ~/zephyr-sdk-*/hosttools/sysroots/x86_64-pokysdk-linux/usr/share/openocd/contrib/60-openocd.rules \
    /etc/udev/rules.d/
sudo udevadm control --reload
sudo usermod -aG plugdev,dialout $USER
```

Log out and in again for the group changes to apply.

In WSL, USB devices are not visible until they are attached from Windows, for example with
[usbipd-win](https://github.com/dorssel/usbipd-win) (`usbipd attach --wsl --busid <busid>`).
Attach the adapter again after every replug or reboot of the board.

## 2. Bench configuration

Keep a separate configuration for the bench, next to `demo.yaml`, so that it does not disturb
the configuration of the full grid:

```bash
cd ~/porcupine/workspace/porcupine-demo/scripts/demo
cp demo.yaml bench.yaml
```

In `bench.yaml`, set:

* `address`: this machine's address on the HaLow network.
* `router.address`: the access point, to test the **Alert** button. Leave it empty if the access
  point is not a Morse Micro device, or SSH to it is not set up.
* `release.region`: the country that you are in.
* `release.wifi`: the SSID and passphrase of the bench network. Boards that are flashed with
  `--erase` (step 4) start with an empty KV store, so they need the network built in.
* `web.event_logo`: remove it, unless you have the logo file.
* `layout`: leave this as a 4 x 4 sequential grid for now. The real IDs of the boards are only
  known once they connect (see step 5).

See [demo_configuration.md](demo_configuration.md) for every option.

`bench.yaml` contains the WiFi passphrase. Don't commit it.

## 3. Build the releases

```bash
cd ~/porcupine/workspace
python3 porcupine-demo/scripts/demo/demo_build.py porcupine-demo/scripts/demo/bench.yaml
```

This builds the 1.0.0 and 1.1.0 releases into `porcupine-demo/build/demo`, and copies the OTA
diffs between them into `scripts/demo/files`, where `coap_server` serves them. The last lines
print the two release directories, for example:

```
Release images: .../build/demo/release-mmecs03-monitor-pixel-1.0.0+723199d3, ...
```

The suffix after `+` is the git hash of `porcupine-demo`, so it changes with every commit.
Rebuild after changing any **firmware** setting in `bench.yaml`, or after pulling new commits.

## 4. Flash the boards

Connect **one board at a time**. The board's OpenOCD configuration always uses the first FTDI
adapter that it finds, and does not support `west flash --serial` to select one. Flash the 1.0.0
release, which contains both MCUboot and the application:

```bash
west release-flash --erase \
    --release porcupine-demo/build/demo/release-mmecs03-monitor-pixel-1.0.0+<hash>
```

`--erase` clears the whole flash, including the KV store. Use it the first time a board is
flashed for the demo, or when its stored state is in doubt. Leave it out to keep the stored
network and other settings.

After flashing, the board resets and the LED cycles through red, green, blue, yellow, cyan and
magenta. It then pulses red once a second until it has joined the HaLow network and reached
`gateway_udp`.

Flash only the 1.0.0 release. Devices reach 1.1.0 over the air, from the controller (step 6).

### Serial console

The board's console is on one of the serial ports of its FTDI adapter, at 115200 baud. Find
the ports with `ls /dev/serial/by-id/`, and open them in turn until one shows the boot log:

```bash
python3 -m serial.tools.miniterm /dev/serial/by-id/<port> 115200
```

Exit with `Ctrl+]`. The console also gives the Zephyr shell. Keep a console open on at least one
board while testing, so that crashes and network errors are visible.

## 5. Write a layout

Boards that are not provisioned have an Infuse ID derived from the STM32 unique ID, so they
don't match the default sequential layout. Give them by their WiFi MAC address instead, which is
usually what is known about each board (for example from the label on the HaLow module). Write
a layout file with the boards in the order that they sit on the desk, in
`porcupine-demo/scripts/demo/bench_grid.json`:

```json
{
  "cols": 4,
  "rows": 1,
  "devices": [
    {"mac": "xx:xx:xx:xx:xx:xx", "x": 0, "y": 0},
    {"mac": "xx:xx:xx:xx:xx:xx", "x": 1, "y": 0},
    {"mac": "xx:xx:xx:xx:xx:xx", "x": 2, "y": 0},
    {"mac": "xx:xx:xx:xx:xx:xx", "x": 3, "y": 0}
  ]
}
```

Point `layout` in `bench.yaml` at it:

```yaml
layout:
  file: bench_grid.json
```

Start the controller with the bench configuration:

```bash
infuse demo_controller porcupine-demo/scripts/demo/bench.yaml
```

Open `http://localhost:8080`. Each cell is labelled with its MAC address, and shows `no data`
until the board connects. The controller reads the MAC address of each board that connects,
and prints `device <ID> is at (<x>, <y>) in the layout` when it matches a cell. From then on,
the board takes part in the LED modes and the other tabs.

A board whose MAC address is not in the layout appears under **Devices not in the layout**,
labelled by its MAC address. If you don't know the MAC addresses, start with an empty
`devices` list and copy them from there, or list them from the API:

```bash
curl -s http://localhost:8080/api/layout | python3 -c '
import json, sys
for d in json.load(sys.stdin)["unknown_devices"]:
    print(d["id"], d.get("mac"))'
```

Setting the LED of one board, with `infuse rpc --id <ID> led_set`, shows which board has which
address.

Paddle Ball needs at least 4 rows and 4 columns. Bench layouts that are smaller can test every
other LED mode. To try Paddle Ball on the bench, make the layout 4 x 4 and leave the cells
without a board empty.

## 6. Validation checklist

Work through the list after each change that is going onto the full grid. Steps that do not
apply to the change can be skipped.

**Services**

1. Every service shows `running` on the **Service Status** tab, and `halow_router` does too
   when `router.address` is set.
2. `gateway_udp` counts every board as active within about a minute of boot.

**Devices**

3. Every cell on the **Devices** tab shows the board's MAC address and version `1.0.0`.
4. In `ACK` mode, every board blinks green on each packet, every 5 seconds. Red blinks mean
   packets that were not acknowledged.
5. **Temperature** shows a reading from every board, and **WiFi** shows the access point,
   channel and signal strength.
6. A throughput test on the **Throughput** tab completes on each board, alone and with two
   boards at once.

**LED modes and alerts**

7. `Off`, `Game of Life` and `Wave` run on every board, and change on all boards at the same
   time. If boards are out of step, check that `sntp_server` is running and that the release
   was built with the bench `address`.
8. **Alert** turns every board red for 1 second, and they then return to the current mode.
9. Switching back to `ACK` restores the per-packet blinks.

**Firmware updates**

10. Select **1.1.0** in the **Firmware** selector. Each board shows the progress of its update,
    reboots and reports `1.1.0`, and then blinks blue on acknowledgements in `ACK` mode.
11. Select **1.0.0**, and check that every board returns to 1.0.0 and blinks green.
12. Set the selector back to **Any**.

**Recovery**

13. Power cycle one board. It rejoins, reports a new boot, and is switched to the current LED
    mode.
14. Turn the access point off for a minute, then on again. Every board pulses red while it is
    disconnected, and rejoins without help.
15. Stop the controller with `Ctrl+C`. Boards that were in another mode return to `ACK`.

## 7. Development builds

### Firmware

To test firmware changes without a full release, build the application directly. Use the cloud
configuration that `demo_build.py` generated for the bench, which points the boards at
`address`:

```bash
west build -b mmecs03/stm32u585xx --sysbuild porcupine-demo/apps/monitor_pixel \
    -d build/mmecs03 -- \
    -DCONFIG_INFUSE_SECURITY_CLOUD_CONFIG_FILE=\"$PWD/porcupine-demo/build/demo/cloud_config.yaml\" \
    -DCONFIG_SNTP_AUTO_DEFAULT_SERVER=\"<address>\" \
    -DCONFIG_SNTP_AUTO_SERVER_PORT=1230
west flash -d build/mmecs03
```

`-d build/mmecs03` keeps this build apart from the `native_sim` build in `build/`. Add
`CONFIG_MONITOR_PIXEL_WIFI_SSID` and `CONFIG_MONITOR_PIXEL_WIFI_PSK` if the board's KV store
does not hold the network.

Development builds have a different signature and git hash from the releases, so there is no
diff to or from them. The **Firmware** selector marks those boards `no update path`. Flash the
1.0.0 release again (step 4) before testing updates.

The demo `prj.conf` must not carry local debug options or network credentials when it is
committed. Pass them on the command line instead, or in an extra file with
`-DEXTRA_CONF_FILE=<file>`.

### Controller and tools

The `porcupine` profile runs the tools from the workspace, so changes to
`scripts/tools` take effect the next time `demo_controller` starts. Changes to the webpage
(`scripts/tools/demo_controller/index.html`) only need a browser reload.

Individual boards can be driven directly while the controller runs, as it provides the gateway
for other `infuse` tools:

```bash
infuse rpc --id <ID> application_info
infuse rpc --id <ID> infuse_states_update --state 128 --clear
infuse tdf_list
```

## Troubleshooting

* **`west release-flash` cannot open the adapter**: check that the board is connected (and
  attached to WSL), that the udev rules are installed, and that only one board is connected.
* **The LED keeps pulsing red**: the board has not joined the network. Check the SSID,
  passphrase and region in the release, and the console for WiFi errors. A board flashed with
  `--erase` from a release without `release.wifi` has no network to join.
* **The LED blinks red every 5 seconds**: the board is on the network, but `gateway_udp` does not
  answer. Check that the release was built with this machine's `address` and the `gateway_udp`
  port, and that the firewall allows UDP 3001 (see [wsl_setup.md](wsl_setup.md) for WSL).
* **Boards never appear in the layout**: the MAC addresses in `bench_grid.json` don't match.
  Compare them with the **Devices not in the layout** list, or with `/api/layout`. The
  controller only matches a board once it has read its MAC address, which can take up to 30
  seconds after it connects if the first read fails.
* **Updates fail or stay pending**: wait for `Key for <ID> ready` from `coap_server` after a
  board connects, and check that the firewall allows UDP 5684.
