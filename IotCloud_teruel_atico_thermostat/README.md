# Teruel Atico thermostat

## Device inventory

Thermostat controller with a SONOFF SI7021 1-wire temperature/humidity sensor and active-HIGH heating relay.

- **Firmware model** `TERUEL_ATICO_THERMOSTAT`
- **Hardware** ESP8266. NodeMCU (4 MB flash).
- **Arduino build** [`nodemcuv2`](platformio.ini), configured version [`v1.0.0`](platformio.ini)

| Location | DB room | DB display name | Registered sensors |
| --- | --- | --- | --- |
| Teruel | Atico | `bcddc29e-0cd8` | Atico (`Thermostat`) |

## Pin mapping

- `D1` (GPIO5): SONOFF SI7021 1-wire temperature/humidity sensor
- `D2` (GPIO4): active-HIGH heating relay (`LOW` = off at boot)
- `D3` (GPIO0): IotCloud factory reset button (`INPUT_PULLUP`)
- `D4` (GPIO2): onboard status LED

The firmware turns heating off after 5 minutes without a valid SI7021 reading (and refuses to turn heating on until a valid reading arrives), and restarts after 15 minutes without IotCloud connectivity (which also turns the relay off).

[Device inventory index](../README.md#device-inventory)
