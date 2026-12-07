# Virtual LED screen setup

How to set up a Linux machine to run a virtual LED screen: a grid of `monitor_pixel` instances
built for `native_sim`, each one an emulated device with its LED drawn in a window. The
instances connect to a server on the same machine, so the whole demo can run without hardware.

Complete [base_setup.md](base_setup.md) first. This guide reuses its virtual environment
(`~/porcupine/.venv`) and runs the demo services with `infuse demo_controller`.

These instructions are for Ubuntu or Debian on an x86-64 machine. Other distributions need the
same packages under their own names.

## 1. System packages

`native_sim` firmware is built with the host compiler as a 32-bit Linux program, which needs the
multilib compiler packages. The LED window uses Tk.

```bash
sudo apt update
sudo apt install --no-install-recommends git cmake ninja-build gperf device-tree-compiler \
    gcc gcc-multilib g++-multilib file make python3-dev python3-tk
```

CMake 3.20.5 or newer is required (`cmake --version`).

## 2. West workspace

Building the firmware needs `porcupine-demo`, `infuse-sdk`, Zephyr and its modules in a west
workspace. Turn `~/porcupine/workspace`, where [base_setup.md](base_setup.md) cloned
`porcupine-demo`, into the workspace, with that clone as the manifest:

```bash
source ~/porcupine/.venv/bin/activate
pip install west
cd ~/porcupine/workspace
west init -l porcupine-demo
west update
```

`west update` downloads several gigabytes, and can take a while.

The profile from [base_setup.md](base_setup.md) already points at this copy of
`porcupine-demo`, so it needs no changes.

## 3. Python build dependencies

Install the Zephyr, module and Infuse-IoT build requirements into the same virtual environment:

```bash
cd ~/porcupine/workspace
west packages pip --install
pip install -r infuse-sdk/scripts/requirements.txt
```

## 4. Build

The Zephyr SDK is not needed for `native_sim`. Select the host compiler instead, for example in
`~/.bashrc`:

```bash
export ZEPHYR_TOOLCHAIN_VARIANT=host
```

Then build the application:

```bash
cd ~/porcupine/workspace
west build -b native_sim porcupine-demo/apps/monitor_pixel
```

The executable is `build/native_sim/monitor_pixel/zephyr/zephyr.exe`. To check it, run a single
instance (`west build -t run`), which prints its LED changes as `@LED` lines. Stop it with
`Ctrl+C`.

The application connects to the server at `127.0.0.1:3001`, which matches the `gateway_udp`
service in the default demo configuration.

### Time synchronisation (optional)

By default, devices synchronise their time from `time.cloudflare.com`. LED modes that schedule
frames (such as Game of Life) need synchronised time. Without internet access, use the demo's
`sntp_server` service by building with:

```bash
west build -b native_sim porcupine-demo/apps/monitor_pixel -- \
    -DCONFIG_SNTP_AUTO_DEFAULT_SERVER=\"127.0.0.1\"
```

If `sntp_server` is not on port 123 (see [base_setup.md](base_setup.md)), also add
`-DCONFIG_SNTP_AUTO_SERVER_PORT=<port>`.

## 5. Run the LED screen

Start the demo services in one terminal, with a configuration whose `layout` matches the grid
below (the default configuration is a 4x4 grid from device ID `0x01000000`):

```bash
source ~/porcupine/.venv/bin/activate
infuse demo_controller ~/porcupine/workspace/porcupine-demo/scripts/demo/demo.yaml
```

Start the instances in a second terminal:

```bash
source ~/porcupine/.venv/bin/activate
cd ~/porcupine/workspace
python3 infuse-sdk/scripts/led_grid/led_grid.py \
    --exe build/native_sim/monitor_pixel/zephyr/zephyr.exe --rows 4 --cols 4
```

A window opens with one cell per instance. Instance `n` (counting row by row from the top left)
uses device ID `0x01000000 + n`. The LEDs show the boot colour cycle, and then blink green as
the server acknowledges each packet. Use `--text` to draw the grid in the terminal instead of a
window, for example over SSH. Closing the window or pressing `Ctrl+C` stops all instances. The
output of each instance is written to a log file (the directory is printed on startup, and set
with `--log-dir`). `led_grid.py --help` lists the other options.

The LED modes and other controls are on the demo controller webpage
(`http://localhost:8080`).

### Larger grids

Each instance is a separate process. For a larger screen, set the same size in `led_grid.py` and
in the `layout` section of the demo configuration, for example 18 columns and 6 rows:

```bash
python3 infuse-sdk/scripts/led_grid/led_grid.py \
    --exe build/native_sim/monitor_pixel/zephyr/zephyr.exe --rows 6 --cols 18
```

```yaml
layout:
  rows: 6
  cols: 18
  base_id: 0x01000000
```

Alternatively, pass the same layout file to `led_grid.py --layout` and to the `layout.file`
option of the demo configuration, to position device IDs freely
(see `porcupine-demo/scripts/tools/led_layout.py`).

### Simulated firmware updates

The default demo configuration serves the files in `porcupine-demo/scripts/demo/files` over CoAP
with DTLS on port 5684, as required by the `coap_download` RPC. Copy a file (up to 420 KiB) into
that directory, wait for `Key for <device ID> ready` from `coap_server` in the controller output,
and download it to a device as a firmware image:

```bash
infuse rpc --id 0x01000000 coap_download --server 127.0.0.1 --port 5684 --resource <file> --dfu
```

The device writes the file to the second slot of its simulated flash, checks it against the
download CRC and requests the upgrade. `native_sim` has no bootloader and cannot reboot, so the
device logs that it cannot reboot and keeps running the same firmware.
