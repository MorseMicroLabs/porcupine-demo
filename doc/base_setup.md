# Base setup

How to set up a fresh Linux machine to run the demo services with `infuse demo_controller`.
These instructions are for Ubuntu or Debian. Other distributions need the same packages under
their own names.

The machine runs the server that the devices connect to. It must be on the same network as the
devices, which for `mmecs03` boards is the WiFi HaLow network.

To run the services in WSL2 on Windows, also follow [wsl_setup.md](wsl_setup.md), which sets up
the networking and firewall rules that let the devices reach WSL.

## 1. System packages

```bash
sudo apt update
sudo apt install git python3 python3-venv
```

Python 3.10 or newer is required.

## 2. Python virtual environment

Install every Python dependency into a virtual environment, rather than into the system Python.
This guide puts the environment in `~/porcupine/.venv`, next to the repository:

```bash
mkdir -p ~/porcupine
python3 -m venv ~/porcupine/.venv
source ~/porcupine/.venv/bin/activate
pip install --upgrade pip
```

Activate the environment (`source ~/porcupine/.venv/bin/activate`) in every new terminal before
running the commands below.

Install the Infuse-IoT python tools from the `main` branch, as the demo needs features that may
not yet be in a release on PyPI:

```bash
pip install "infuse_iot @ git+https://github.com/Embeint/python-tools.git@main"
```

Check that the `infuse` command is available:

```bash
infuse --version
```

## 3. Demo repository

The demo services only need this repository. Clone it into `~/porcupine/workspace`, the
directory that later becomes the west workspace if you also build firmware
(see [virtual_screen_setup.md](virtual_screen_setup.md)). The same copy is then used for both, and
nothing needs to move:

```bash
mkdir -p ~/porcupine/workspace
cd ~/porcupine/workspace
git clone git@github.com:MorseMicroLabs/porcupine-demo.git
```

## 4. Register the demo tools

The demo tools (`demo_controller`, `sntp_server`, `coap_server` and `iperf_server`) are in
`porcupine-demo/scripts/tools`. Register them with an Infuse-IoT profile, using an absolute path:

```bash
infuse profile configure --name porcupine \
    --custom-tools ~/porcupine/workspace/porcupine-demo/scripts/tools
infuse profile set --name porcupine
```

The tools now appear in `infuse --help`.

## 5. Network permissions

The SNTP server listens on UDP port 123, and Linux reserves ports below 1024 for root. Allow
unprivileged processes to bind to port 123 and above, without running the tools as root:

```bash
echo "net.ipv4.ip_unprivileged_port_start=123" | sudo tee /etc/sysctl.d/99-porcupine-sntp.conf
sudo sysctl --system
```

Alternatively, set another port for `sntp_server` in the configuration. Devices then need a
firmware build with a matching `CONFIG_SNTP_AUTO_SERVER_PORT`.

If a firewall is enabled, allow the ports used by the default configuration:

| Port | Protocol | Service                     |
|------|----------|-----------------------------|
| 3001 | UDP      | `gateway_udp` (devices)     |
| 123  | UDP      | `sntp_server`               |
| 5684 | UDP      | `coap_server` (DTLS)        |
| 5001 | UDP, TCP | `iperf_server`              |
| 8080 | TCP      | Status webpage              |

For example, with `ufw`:

```bash
sudo ufw allow 3001,123,5684/udp
sudo ufw allow 5001
sudo ufw allow 8080/tcp
```

## 6. Configuration

`porcupine-demo/scripts/demo/demo.yaml` is the example configuration, with paths relative to the
file. Copy it to adapt it to the demo. Keep the copy in the same directory, so the relative paths
still work:

```bash
cd ~/porcupine/workspace/porcupine-demo/scripts/demo
cp demo.yaml local.yaml
```

Update `local.yaml` for this demo:

* `layout`: the device grid. Use either `rows`, `cols` and `base_id`, or a layout file, which
  can give the devices by their WiFi MAC address (see
  [demo_configuration.md](demo_configuration.md)).
* `address`: the address of this machine on the device network. Throughput tests from the
  webpage need this setting. Services listen on every interface by default.

The devices must be built with a cloud configuration that points at this machine's address on
the device network (see `apps/monitor_pixel/README.rst`).

See [demo_configuration.md](demo_configuration.md) for every option in the file, which options
are built into the firmware, and how to build matching releases with `demo_build.py`.

## 7. Run

```bash
source ~/porcupine/.venv/bin/activate
infuse demo_controller ~/porcupine/workspace/porcupine-demo/scripts/demo/local.yaml
```

Open `http://<machine address>:8080` in a browser. The **Service Status** tab shows each service
as `running` once it responds. Press `Ctrl+C` to stop the controller and its services.

See `scripts/tools/README.rst` for a description of the tools and the webpage.

To run a virtual grid of devices on this machine instead of hardware, continue with
[virtual_screen_setup.md](virtual_screen_setup.md). To test on a handful of `mmecs03` boards,
follow that guide and then [bench_setup.md](bench_setup.md).

## Updating

```bash
source ~/porcupine/.venv/bin/activate
pip install --upgrade --force-reinstall --no-deps \
    "infuse_iot @ git+https://github.com/Embeint/python-tools.git@main"
git -C ~/porcupine/workspace/porcupine-demo pull
```
