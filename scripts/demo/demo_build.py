#!/usr/bin/env python3

"""Build the Monitor Pixel demo releases and the OTA diffs between them

Two releases of ``apps/monitor_pixel`` are built for the MMECS03 with the options from the
``release`` section of the demo controller configuration (signing key, HaLow regulatory region
and WiFi network), and with the cloud and SNTP endpoints set to the demo services on
``address``:

  * 1.0.0: the base application
  * 1.1.0: blinks the blue LED on TDF acknowledgments instead of the green LED
    (CONFIG_MONITOR_PIXEL_LED_BLUE_ACK), and is built with a forced git hash so that the
    two releases are distinguishable on the demo controller webpage.

CPatch diffs are then generated in both directions and copied into the ``coap_server``
directory, for devices to download with the ``coap_download`` RPC. The releases and diffs are
described by ``releases.yaml`` in the same directory, which the demo controller reads to update
devices to the version selected on the Devices tab:

  python3 porcupine-demo/scripts/demo/demo_build.py porcupine-demo/scripts/demo/demo.yaml
"""

import argparse
import pathlib
import shutil
import subprocess
import sys
import zlib
from typing import Any

import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent.parent
WORKSPACE_DIR = REPO_DIR.parent

APPLICATION = REPO_DIR / "apps" / "monitor_pixel"
BOARD = "mmecs03/stm32u585xx"
OUTPUT_PREFIX = "release-mmecs03-monitor-pixel"
# Default Infuse-IoT network key, not secure (matches the gateway_udp default network ID)
NETWORK_KEY = WORKSPACE_DIR / "infuse-sdk" / "lib" / "security" / "default_network.yaml"

GATEWAY_UDP_DEFAULT_PORT = 3001
SNTP_DEFAULT_PORT = 123

BASE_VERSION = "1.0.0"
UPDATE_VERSION = "1.1.0"
UPDATE_CONFIGS = ["CONFIG_MONITOR_PIXEL_LED_BLUE_ACK=y"]
# Shown on the demo controller webpage
BASE_DESCRIPTION = "Green LED on acknowledgments"
UPDATE_DESCRIPTION = "Blue LED on acknowledgments"
# Release index read by the demo controller, in the coap_server directory
RELEASE_INDEX = "releases.yaml"


class DemoConfig:
    """Options from the demo controller configuration that the releases depend on"""

    def __init__(self, path: pathlib.Path):
        with path.open("r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
        base = path.parent

        def section(parent: dict, name: str) -> dict[str, Any]:
            value = parent.get(name) or {}
            if not isinstance(value, dict):
                sys.exit(f"{path}: '{name}' must be a mapping")
            return value

        self.address = config.get("address")
        if not self.address or self.address == "0.0.0.0":
            sys.exit(
                f"{path}: 'address' must be the address devices use to reach this machine"
            )

        release = section(config, "release")
        wifi = section(release, "wifi")
        if "signing_key" not in release:
            sys.exit(f"{path}: 'release.signing_key' is required to build releases")
        self.signing_key = (base / str(release["signing_key"])).resolve()
        if not self.signing_key.is_file():
            sys.exit(f"{path}: 'release.signing_key' not found: {self.signing_key}")
        self.region = str(release.get("region", "AU")).upper()
        if len(self.region) != 2 or not self.region.isalpha():
            sys.exit(f"{path}: 'release.region' must be a two letter country code")
        self.wifi_ssid = str(wifi.get("ssid") or "")
        self.wifi_psk = str(wifi.get("psk") or "")
        if len(self.wifi_ssid.encode()) > 32:
            sys.exit(f"{path}: 'release.wifi.ssid' must be at most 32 bytes")
        if self.wifi_psk and not 8 <= len(self.wifi_psk) <= 63:
            sys.exit(f"{path}: 'release.wifi.psk' must be 8 to 63 characters")
        if self.wifi_psk and not self.wifi_ssid:
            sys.exit(f"{path}: 'release.wifi.psk' requires 'release.wifi.ssid'")

        services = section(config, "services")
        gateway = section(services, "gateway_udp")
        if "key" not in gateway:
            sys.exit(f"{path}: 'services.gateway_udp.key' is required")
        self.cloud_private_key = (base / str(gateway["key"])).resolve()
        self.cloud_port = int(gateway.get("port", GATEWAY_UDP_DEFAULT_PORT))

        sntp = section(services, "sntp_server")
        self.sntp_port = (
            int(sntp.get("port", SNTP_DEFAULT_PORT))
            if sntp.get("enabled", True)
            else None
        )

        coap = section(services, "coap_server")
        if "directory" not in coap:
            sys.exit(f"{path}: 'services.coap_server.directory' is required")
        self.coap_directory = (base / str(coap["directory"])).resolve()


def kconfig_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def write_cloud_config(cfg: DemoConfig, output: pathlib.Path) -> pathlib.Path:
    """Cloud configuration for the gateway_udp server on the demo network"""
    with cfg.cloud_private_key.open("rb") as f:
        key = serialization.load_pem_private_key(f.read(), password=None)
    if not isinstance(key, x25519.X25519PrivateKey):
        sys.exit(f"{cfg.cloud_private_key} is not an X25519 private key")
    cloud = {
        "key": key.public_key().public_bytes_raw(),
        "url": cfg.address,
        "port": cfg.cloud_port,
    }
    path = output / "cloud_config.yaml"
    with path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(cloud, f, sort_keys=False)
    return path


def write_release(
    cfg: DemoConfig,
    output: pathlib.Path,
    cloud_config: pathlib.Path,
    version: str,
    extra_configs: list[str],
) -> pathlib.Path:
    configs = [f"CONFIG_WIFI_MORSEMICRO_REGION={kconfig_string(cfg.region)}"]
    # Empty values keep the network already stored in the KV store
    if cfg.wifi_ssid:
        configs.append(
            f"CONFIG_MONITOR_PIXEL_WIFI_SSID={kconfig_string(cfg.wifi_ssid)}"
        )
    if cfg.wifi_psk:
        configs.append(f"CONFIG_MONITOR_PIXEL_WIFI_PSK={kconfig_string(cfg.wifi_psk)}")
    if cfg.sntp_port is not None:
        configs.append(f"CONFIG_SNTP_AUTO_DEFAULT_SERVER={kconfig_string(cfg.address)}")
        configs.append(f"CONFIG_SNTP_AUTO_SERVER_PORT={cfg.sntp_port}")
    configs += extra_configs

    release = {
        "application_folder": str(APPLICATION),
        "output_prefix": OUTPUT_PREFIX,
        "board": BOARD,
        "signing_key": str(cfg.signing_key),
        "network_key": str(NETWORK_KEY),
        "cloud_public_key": str(cloud_config),
        "version_override": version,
        "extra_configs": configs,
    }
    path = output / f"monitor_pixel-{version}.yaml"
    with path.open("w", encoding="utf-8") as f:
        f.write(f"# Generated by {pathlib.Path(__file__).name}, do not edit\n")
        yaml.safe_dump(release, f, sort_keys=False)
    return path


def write_release_index(
    directory: pathlib.Path, releases: list[dict[str, str]], diffs: list[dict[str, Any]]
):
    """Describe the releases and diffs for the demo controller"""
    path = directory / RELEASE_INDEX
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(f"# Generated by {pathlib.Path(__file__).name}, do not edit\n")
        yaml.safe_dump({"releases": releases, "diffs": diffs}, f, sort_keys=False)
    # The controller may read the index at any time, never let it see a partial file
    tmp.replace(path)


def run(cmd: list[str], cwd: pathlib.Path):
    print(f"\n$ {' '.join(cmd)}", flush=True)
    if subprocess.run(cmd, cwd=cwd, check=False).returncode != 0:
        sys.exit(f"Command failed: {' '.join(cmd)}")


def release_build(release: pathlib.Path, output: pathlib.Path, git_args: list[str]):
    run(["west", "release-build", "--release", str(release), *git_args], output)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "config",
        type=pathlib.Path,
        nargs="?",
        default=SCRIPT_DIR / "demo.yaml",
        help="Demo controller configuration (default: demo.yaml next to this script)",
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=REPO_DIR / "build" / "demo",
        help="Directory for the release configurations and outputs, must be inside the "
        "porcupine-demo repository (default: porcupine-demo/build/demo)",
    )
    parser.add_argument(
        "--git-hash",
        type=str,
        help=f"Git hash forced on the {UPDATE_VERSION} release (default: the inverse of HEAD)",
    )
    parser.add_argument(
        "--git-checks",
        action="store_true",
        help="Run the release-build repository checks (requires clean repositories and "
        "network access to the git remotes)",
    )
    args = parser.parse_args()

    cfg = DemoConfig(args.config.resolve())
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)

    # release-build reads the version hash from the repository containing the release file
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=output,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    # Distinct from HEAD, and stable across runs so that rebuilds replace the same release
    update_hash = (args.git_hash or f"{int(head[:8], 16) ^ 0xFFFFFFFF:08x}").lower()
    if update_hash[:8] == head[:8]:
        sys.exit("The forced git hash must differ from HEAD")

    base_dir = output / f"{OUTPUT_PREFIX}-{BASE_VERSION}+{head[:8]}"
    update_dir = output / f"{OUTPUT_PREFIX}-{UPDATE_VERSION}+{update_hash[:8]}"

    cloud_config = write_cloud_config(cfg, output)
    base_release = write_release(cfg, output, cloud_config, BASE_VERSION, [])
    update_release = write_release(
        cfg, output, cloud_config, UPDATE_VERSION, UPDATE_CONFIGS
    )

    # Remove previous outputs so that stale diffs are not left behind
    for d in (base_dir, update_dir):
        shutil.rmtree(d, ignore_errors=True)

    git_args = [] if args.git_checks else ["--skip-git"]
    release_build(base_release, output, git_args)
    release_build(update_release, output, git_args + ["--force-git-hash", update_hash])
    for d in (base_dir, update_dir):
        if not (d / "manifest.yaml").exists():
            sys.exit(f"Expected release {d} was not created")

    # Upgrade and downgrade diffs, written to `<new release>/diffs/<original version>.bin`
    run(
        ["west", "release-diff", "--input", str(base_dir), "--output", str(update_dir)],
        output,
    )
    run(
        ["west", "release-diff", "--input", str(update_dir), "--output", str(base_dir)],
        output,
    )

    cfg.coap_directory.mkdir(parents=True, exist_ok=True)
    base_hash = head[:8]
    update_hash = update_hash[:8]
    releases = [
        {
            "version": BASE_VERSION,
            "git_hash": base_hash,
            "description": BASE_DESCRIPTION,
        },
        {
            "version": UPDATE_VERSION,
            "git_hash": update_hash,
            "description": UPDATE_DESCRIPTION,
        },
    ]
    diffs = []
    print(f"\nDiffs served from {cfg.coap_directory}:")
    for orig_dir, new_dir, orig, new in (
        (base_dir, update_dir, releases[0], releases[1]),
        (update_dir, base_dir, releases[1], releases[0]),
    ):
        src = new_dir / "diffs" / f"{orig['version']}+{orig['git_hash']}.bin"
        dst = (
            cfg.coap_directory
            / f"monitor_pixel-{orig['version']}-to-{new['version']}.bin"
        )
        shutil.copyfile(src, dst)
        data = dst.read_bytes()
        diffs.append(
            {
                "from": orig["git_hash"],
                "to": new["git_hash"],
                "resource": dst.name,
                "length": len(data),
                # CRC32 (IEEE) validated by the device after the download
                "crc": zlib.crc32(data),
            }
        )
        print(
            f"  {dst.name:36s} {len(data):7d} bytes  ({orig_dir.name} -> {new_dir.name})"
        )
    write_release_index(cfg.coap_directory, releases, diffs)
    print(f"Release index: {cfg.coap_directory / RELEASE_INDEX}")

    print(f"\nRelease images: {base_dir}, {update_dir}")


if __name__ == "__main__":
    main()
