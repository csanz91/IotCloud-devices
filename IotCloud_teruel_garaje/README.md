# Teruel garage and garden gate controller

## Device inventory

Dual momentary relay controller for the Teruel garage door and garden gate.

- **Firmware model** `TERUEL_GARAJE`
- **Hardware** ESP8266. Custom NodeMCU (4 MB flash).
- **Arduino build** [`nodemcuv2`](platformio.ini), configured version [`v1.0.0`](platformio.ini)

| Location | DB room | DB display name | Registered sensors |
| --- | --- | --- | --- |
| Teruel | Garaje | `18fe349b-1e5b` | Garaje (`toggle/garage`), Jardin (`toggle/gate`) |

## Pin mapping

Both relay outputs are **active-LOW** open-drain with internal pull-up (idle `HIGH`, pulsed `LOW`), matching the original Espruino `puerta_dentro.js` wiring:

- `D2` (GPIO4): `garaje` relay, 400 ms active-LOW pulse
- `D1` (GPIO5): `jardin` relay, 600 ms active-LOW pulse
- `D3` (GPIO0): IotCloud factory reset button (`INPUT_PULLUP`)
- `D0` (GPIO16): status LED

The firmware restarts after 15 minutes without IotCloud connectivity.

[Device inventory index](../README.md#device-inventory)
