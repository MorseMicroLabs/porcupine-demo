# WSL setup

How to run `infuse demo_controller` inside WSL2 on a Windows machine, so that devices on the
WiFi HaLow network can reach its services. Follow [base_setup.md](base_setup.md) inside the WSL
distribution for everything else. This page only covers the Windows side.

WSL2 runs in NAT mode by default. In NAT mode it sits on a private virtual network behind Windows,
and connections that devices start towards the Windows address never reach the services in WSL.
Outbound traffic from WSL, such as `ping` to a device, still works, which makes this easy to miss.
Two changes fix this:

1. Mirrored networking, so that WSL shares the Windows network interfaces and addresses.
2. Hyper-V firewall rules, so that inbound traffic from the devices is let through to WSL.

Both changes are made from Windows, and the firewall rules need an administrator PowerShell.

## 1. Mirrored networking

Mirrored networking requires Windows 11 22H2 or newer, and a recent WSL. Update WSL from
PowerShell:

```powershell
wsl --update
```

Create or edit `%USERPROFILE%\.wslconfig` (for example `C:\Users\<user>\.wslconfig`) and set:

```ini
[wsl2]
networkingMode=mirrored
```

Restart WSL to apply it. Every running distribution is stopped:

```powershell
wsl --shutdown
```

Open the distribution again and check the mode and addresses:

```bash
wslinfo --networking-mode   # mirrored
ip -4 -br addr
```

The WiFi interface that Windows uses for the HaLow network now appears in WSL with the same
address as in Windows. Use that address as `address` in the demo configuration, and as the
cloud and SNTP server address built into the firmware (see
[demo_configuration.md](demo_configuration.md)).

## 2. Firewall rules

In mirrored mode, inbound traffic to WSL passes through the Hyper-V firewall. That firewall blocks
inbound connections by default. It is separate from the normal Windows Defender Firewall
rules: rules that allow a Windows program, such as the `Python` rules that Windows offers to
create, do not match programs running inside WSL.

Show the current WSL settings and rules from an administrator PowerShell. The VM creator ID
`{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}` identifies WSL:

```powershell
$wsl = '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}'
Get-NetFirewallHyperVVMSetting -PolicyStore ActiveStore -Name $wsl
Get-NetFirewallHyperVRule -VMCreatorId $wsl | Format-Table Name, Direction, Action, Protocol, LocalPorts, Enabled
```

`DefaultInboundAction : Block` means that only ports with an allow rule are reachable.

Allow the ports used by the demo services:

| Port | Protocol | Service                 | Used by                                  |
|------|----------|-------------------------|------------------------------------------|
| 3001 | UDP      | `gateway_udp`           | Devices sending data and receiving RPCs  |
| 123  | UDP      | `sntp_server`           | Device time synchronisation              |
| 5684 | UDP      | `coap_server` (DTLS)    | Firmware updates (`coap_download`)       |
| 5001 | UDP, TCP | `iperf_server`          | Throughput tests                         |
| 8080 | TCP      | Status webpage          | Browsers on other machines               |

The ports are the defaults. If the demo configuration sets different ones (for example a
different `sntp_server` port), use those instead.

```powershell
$wsl = '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}'
New-NetFirewallHyperVRule -Name PorcupineDemoUdp -DisplayName 'Porcupine demo (UDP)' `
    -Direction Inbound -VMCreatorId $wsl -Protocol UDP -LocalPorts 3001,123,5684,5001 -Action Allow
New-NetFirewallHyperVRule -Name PorcupineDemoTcp -DisplayName 'Porcupine demo (TCP)' `
    -Direction Inbound -VMCreatorId $wsl -Protocol TCP -LocalPorts 5001,8080 -Action Allow
```

The rules take effect immediately, without restarting WSL. To change the ports later, remove a
rule and create it again:

```powershell
Remove-NetFirewallHyperVRule -Name PorcupineDemoUdp
```

A browser on the Windows machine itself reaches the webpage on `http://localhost:8080` without
any rule. The TCP 8080 rule is only needed for other machines.

Alternatively, allow every inbound connection to WSL. This is simpler, but it exposes every
service running in WSL to the network that Windows is connected to:

```powershell
Set-NetFirewallHyperVVMSetting -Name '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' -DefaultInboundAction Allow
```

## 3. Port conflicts with Windows

In mirrored mode, Windows and WSL share port numbers. A service in WSL can't bind a port
that a Windows program already uses. The usual conflict is UDP port 123, which the Windows Time
service (`W32Time`) binds while it is running. Check from PowerShell:

```powershell
Get-Service W32Time
Get-NetUDPEndpoint -LocalPort 123 -ErrorAction SilentlyContinue
```

If port 123 is taken, `sntp_server` fails to start and is shown as restarting on the
**Service Status** tab. Either stop the Windows Time service while the demo runs
(`Stop-Service W32Time` from an administrator PowerShell), or set another `sntp_server` port. The
firmware must then be built with the same port, and the firewall rule updated to match.

Also follow the port 123 step of [base_setup.md](base_setup.md) inside WSL, as Linux still
reserves ports below 1024 for root.

## 4. Check

Start the controller in WSL as described in [base_setup.md](base_setup.md), then:

* Open `http://<address>:8080` from another machine on the network. The page loads only if the
  TCP rule works.
* On the **Service Status** tab, `gateway_udp` should count the active devices within about a
  minute of the devices connecting to the HaLow network. The probes on that tab run on the
  machine itself and pass even when the firewall blocks the devices. Device activity is the
  real test.
* On the **Devices** tab, devices should show their firmware version once they announce. The
  **Temperature** and **WiFi** tabs fill in as their readings arrive.

If no devices appear:

* Check that `wslinfo --networking-mode` prints `mirrored`. A Windows or WSL update, or an
  edit to `.wslconfig`, can revert it.
* Check that the firmware's cloud address is the address on the HaLow network shown by
  `ip -4 -br addr` in WSL.
* Check that the Hyper-V rules are listed and enabled with `Get-NetFirewallHyperVRule`.
* Check that a VPN or another network adapter on Windows is not routing the HaLow subnet.
