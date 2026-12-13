# Arctic Spas — Home Assistant Integration

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=jkol&repository=ha-arctic-spas&category=integration)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/jkol/ha-arctic-spas)](https://github.com/jkol/ha-arctic-spas/releases)
[![License](https://img.shields.io/github/license/jkol/ha-arctic-spas.svg)](https://github.com/jkol/ha-arctic-spas/blob/main/LICENSE)
[![HACS Validation](https://github.com/jkol/ha-arctic-spas/actions/workflows/validate.yml/badge.svg)](https://github.com/jkol/ha-arctic-spas/actions/workflows/validate.yml)
[![hassfest](https://github.com/jkol/ha-arctic-spas/actions/workflows/hassfest.yml/badge.svg)](https://github.com/jkol/ha-arctic-spas/actions/workflows/hassfest.yml)

A HACS-compatible Home Assistant integration for [Arctic Spas](https://www.arcticspas.com/) hot tubs. Supports two connection modes: **Direct** (local network, no cloud; WebSocket or the spa's local MQTT bridge, chosen automatically) and **Cloud** (dealer portal + AWS IoT MQTT).

## Features

| Platform | Entities | Notes |
|---|---|---|
| **Climate** | Water temperature control | Set target temp; current temp display |
| **Binary Sensor** | Connected, Problem, Exhaust fan, Economy mode | Problem = any active error code (diagnostic) |
| **Sensor** | Water temp, setpoint, pH, ORP (chlorine), filter status, heater state, power consumption, error codes | pH and ORP appear when the spa reports them |
| **Switch** | Lights, Filter suspension, Pumps 2–5, Blowers 1–2, SDS, YESS, Fogger | Optional hardware only shown if present |
| **Select** | Pump 1 speed, SpaBoy CL range | off / low / high |
| **Button** | Filter boost, SpaBoy boost, Easy Mode | |
| **Number** | Filter frequency, Filter duration | Schedule configuration |

Optional controls (Spa Boy®, SDS, YESS, fogger, blowers, pump 4/5, exhaust) are only exposed when present in your spa's configuration. Easy Mode and Filter Suspension are Cloud-only.

## Requirements

- Home Assistant 2024.1.0 or newer
- [HACS](https://hacs.xyz/) installed
- Arctic Spas hot tub with a **YOC controller** running **YOC firmware 3.x or newer**
- **Spas with Ecopak controls are not supported.** Ecopak is a different controller platform (it's the one the Arctic Spas DirectConnect app works with), not an older YOC version. It doesn't serve the local WebSocket on port 8765, and its cloud feed doesn't match the YOC topics this integration reads. See [issue #2](https://github.com/jkol/ha-arctic-spas/issues/2).
  - Direct mode: spa reachable on your local network (port 8765 for the WebSocket, or port 1883 for the local MQTT bridge on firmware YOC 3.2.14 and newer)
  - Cloud mode: a My Arctic Spa portal account (dealer.myarcticspa.com)

## Connection Modes

| Feature | Direct | Cloud |
|---|---|---|
| Internet required | No | Yes |
| Update frequency | Real-time push (full state refreshed about every 60 s) | Real-time push |
| Power monitoring | Yes | Yes |
| Heater state sensors | Yes | Yes |
| Economy / exhaust sensors | Yes | Yes |
| Easy Mode button | — | Yes |
| Filter suspension | — | Yes |
| SpaBoy pH/ORP | Yes | Yes |
| Filter schedule config | Yes | Yes |

### Direct (recommended)

Connects directly to the spa on your local network. No internet required. Real-time push updates, power monitoring, and full control with just the spa's local IP address.

The integration picks the local transport automatically:

- **Older firmware:** WebSocket on port 8765.
- **YOC 3.2.14 and newer:** the spa restricts its local WebSocket to its own on-board screen, so the integration uses the spa's local MQTT bridge on port 1883 instead. It carries the same telemetry, and the same command set as the WebSocket.

You don't need to configure anything. The transport is detected when you add the spa, and the choice is remembered. If you already had a Direct entry that stopped working after a spa firmware update, it detects the new transport and recovers on the next Home Assistant restart (or integration reload). You don't need to remove and re-add it.

If the spa's IP changes (e.g. DHCP reassignment), the integration will automatically find the new IP via the spa's MAC address in the ARP table and persist the change.

### Cloud

Authenticates with the My Arctic Spa dealer portal (`dealer.myarcticspa.com`) using your email and password, then connects to AWS IoT Core MQTT for real-time telemetry and commands. Unlocks Easy Mode and Filter Suspension controls not available in Direct mode. Your credentials are stored in HA's encrypted config storage. JWT tokens are refreshed automatically.

## Installation

### Via HACS (recommended)

1. In HACS, click the three-dot menu → **Custom repositories**
2. Add `https://github.com/jkol/ha-arctic-spas` with category **Integration**
3. Find "Arctic Spas" in the HACS store and install it
4. Restart Home Assistant

### Manual

Copy `custom_components/arctic_spas/` into your HA `config/custom_components/` directory and restart.

## Configuration

1. Go to **Settings → Devices & Services → Add Integration**
2. Search for **Arctic Spas**
3. Choose your connection mode and follow the prompts:
   - **Direct**: enter your spa's local IP address
   - **Cloud**: enter your My Arctic Spa portal email and password (dealer.myarcticspa.com)

If your Cloud account has multiple spas, you'll be prompted to choose one.

A DHCP reservation is recommended for Direct mode so the spa's IP doesn't change between reboots.

## Dashboard

The water chemistry sensors work well as gauge cards.

### pH Level

```yaml
type: gauge
entity: sensor.spa_ph_level
name: Spa pH level
min: 6.2
max: 8.8
needle: true
segments:
  - from: 6.2
    color: "#db4437"
  - from: 6.8
    color: "#ffa600"
  - from: 7.2
    color: "#43a047"
  - from: 7.8
    color: "#ffa600"
  - from: 8.2
    color: "#db4437"
```

### Chlorine Level (ORP)

```yaml
type: gauge
entity: sensor.spa_chlorine_level
name: Spa chlorine level
min: 350
max: 950
needle: true
segments:
  - from: 350
    color: "#db4437"
  - from: 400
    color: "#ffa600"
  - from: 500
    color: "#43a047"
  - from: 750
    color: "#ffa600"
  - from: 900
    color: "#db4437"
```

## Technical Notes

### Direct mode
- The transport is auto-detected and stored with the config entry. Detection tries the WebSocket first, then falls back to the MQTT bridge when the WebSocket is refused or restricted
- WebSocket endpoint (older firmware): `ws://<spa-ip>:8765`
- On YOC 3.2.14 and newer, the spa accepts the WebSocket upgrade but immediately closes it with code `1008` ("local screen only") for any client other than its own touchscreen. This is expected and handled automatically
- Local MQTT bridge (YOC 3.2.14 and newer): anonymous, plaintext broker at `<spa-ip>:1883` (no TLS or authentication). The integration subscribes to `/local/lpc` for the same telemetry messages the WebSocket carries, and publishes `{"query": 0}` and commands to `/local/websocket`
- If a spa already stored as WebSocket starts rejecting the connection with "local screen only" (for example after a firmware update), the integration switches to the MQTT bridge, saves the change and retries
- Commands use the same JSON as the WebSocket on either transport. Over the MQTT bridge, command delivery has so far been verified for lights only
- On connect, sends `{"query": 0}` to trigger a full state dump; the spa then pushes `live` updates as values change
- Commands are JSON sent on the same connection (e.g. `{"P1next": 1}`, `{"setTSP": 102}`)
- `{"P1next": 1}` advances Pump 1 by one position in its cycle (off → low → high → off); it does not set a speed directly. Selecting a Pump 1 speed therefore sends as many pulses as needed, confirming each step from the spa's live state, and does nothing if the pump is already at that speed. The same applies in Cloud mode
- Reconnects automatically with exponential backoff (5 s → 10 s → 30 s → 60 s → 120 s), on either transport
- A 30 s WebSocket ping (or the 60 s MQTT keepalive) detects dead links. The spa pushes live updates mainly when values change, so an idle spa can be quiet for minutes; the integration therefore sends `{"query": 0}` every 60 s to request a full state snapshot
- If no application message is received for 90 s (WebSocket pings and MQTT keepalives do not count) the connection is dropped and reconnected
- Live telemetry reports pump speed as `0` (off), `15` (low) and `100` (high) on YOC 3.x; the integration treats `15` as low, anything above `15` as high, and the legacy values `1` and `2` (from the pre-3.x protocol) still map to low and high
- Power consumption is `current_adc × 1.87 W` (calibrated against an external watt meter), plus 1500 W while the heater is in warmup/heating — the current sensor under-reads the heater element (~5.4 kW actual vs ~3.9 kW reported, measured against the utility meter)

### Cloud mode
- Authenticates at `https://dealer-api.myarcticspa.com/api/login` → JWT (RS256, ~1 hr expiry)
- Connects to AWS IoT Core MQTT over port 443 using WebSocket transport
- Subscribes to per-spa topics: `live`, `sett`, `const`, `error`, `connection-status`
- Commands published to `arcticspa/{dealership_id}/{spa_id}/command`
- Token refreshed automatically via `/api/refresh` before expiry; falls back to full re-login if needed

## Troubleshooting

### Direct mode: "Cannot connect"
- Confirm the spa's IP address in your router's DHCP client list
- Ensure port 8765 (WebSocket) or port 1883 (MQTT bridge, YOC 3.2.14 and newer) is reachable from your HA host. Either one is enough
- Verify the spa is running YOC firmware 3.x — earlier firmware uses a different protocol not supported by this integration
- If Cloud mode logs `settings not received` and Direct mode can't connect on either port 8765 or port 1883, the spa probably has Ecopak controls, which aren't supported
- Check HA logs (**Settings → System → Logs**) for details

### Direct mode: "local screen only" in the logs
- On YOC 3.2.14 and newer the spa closes the local WebSocket with code `1008` ("local screen only") for anything other than its own touchscreen. This is expected, not a fault
- The integration detects it and uses the spa's local MQTT bridge on port 1883 instead, then remembers the choice. No reconfiguration is needed
- An existing Direct entry that stopped working after a firmware update recovers on its own after a Home Assistant restart or integration reload
- If it still can't connect, make sure port 1883 on the spa is reachable from your HA host (check for VLAN or firewall rules)

### Cloud mode: "Invalid credentials"
- Use the email and password for the My Arctic Spa dealer portal (`dealer.myarcticspa.com`), not the mobile app
- To update credentials: **Settings → Devices & Services → Arctic Spas → Configure**

### Cloud mode: "No spas found"
- Ensure at least one spa is registered to your account in the dealer portal

### Entities show as "Unavailable"
- Check the **Connected** binary sensor — if it's off, the spa or network is unreachable
- Direct mode reconnects automatically; Cloud mode re-authenticates and reconnects automatically
- Before 0.3.7, Direct mode could reconnect about every 90 s while the spa was idle (warning `no message received for 90s — forcing reconnect`); this is fixed in 0.3.7

### Pump 1 shows "Off" while running on Low
- This was a pump state mapping bug, fixed in 0.3.7

### Pump 1 briefly passes through another speed
- The controller only cycles Pump 1 off → low → high → off, so reaching some speeds means passing through another one. Selecting High from Off briefly runs the pump on Low first, and selecting Off from Low briefly runs it on High first. This is the spa's own cycle order and is handled automatically
- Before 0.4.1, a speed change sent a single step, so Off → High stopped at Low and Low → Off stopped at High; selecting the speed again was needed. This is fixed in 0.4.1

### Optional entities not appearing (pH, ORP, blowers, power, etc.)
- Starting in 0.4.2, Home Assistant shows each pH and ORP reading and status as soon as the spa sends it, even if the API shows `spaboy_connected: false`. If the spa reports Spa Boy® as installed, Home Assistant still creates all four sensors at startup. See [issue #5](https://github.com/jkol/ha-arctic-spas/issues/5).
- Spa Boy® Boost, CL Range and other optional hardware controls still require the spa to report the hardware in its `sett` topic
- Easy Mode and Filter Suspension are Cloud-only — they will not appear in Direct mode
- Power and heater state sensors require the spa to report a CT clamp value

### Commands don't take effect
- Some commands are blocked by the spa's internal state (e.g. temperature change during overtemperature, certain commands during filter boost)
- Check the **Filter Status** and **Errors** sensors for active blocking conditions

## Contributing

Pull requests are welcome. For major changes, please open an issue first.

- Report bugs: [GitHub Issues](https://github.com/jkol/ha-arctic-spas/issues)

## License

MIT
