# ESP32 DS18B20 thermostat

## Device inventory

DS18B20 room thermostat with an active-low heating relay.

- **Firmware model** `ESP32_DS18B20_THERMOSTAT`
- **Hardware** ESP32. Custom NodeMCU-32S build. Board vendor unknown.
- **Arduino build** [`nodemcu-32s`](platformio.ini), configured version [`v1.3.5`](platformio.ini)

**Registry and broker snapshot** 28 December 2026, 21:36 CET.

No device in the registry uses this firmware. Its only unit, the Teruel bedrooms thermostat `20d74dbf-713c`, was replaced on 28 December 2026 by a [SONOFF Dual R3 Lite thermostat](../IotCloud_sonoff_dual_r3_lite_thermostat/README.md) because of frequent power losses. A bad power supply is suspected.

- **Device ID** `5c7f7e7ed9e1f9000989c37f`, sensor `20d74dbf-713c_Thermostat`, last firmware `v1.3.5`
- **Last reading** 28 December 2026, 17:06 UTC. Its history now belongs to `a4c049e8-1f84_Thermostat`.

The firmware restarts after 15 minutes without IotCloud connectivity. On the retired unit, from 13 to 18 November 2026, uptime telemetry showed 12 resets. One coincided with the v1.3.4 OTA on 18 November. The cause of the other resets is unconfirmed.

[Device inventory index](../README.md#device-inventory)
