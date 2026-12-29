# IotCloud_sonoff_dual_r3_lite_thermostat

## Device inventory

DS18B20 thermostat with relay 1 as the heating output. Two units: Habitaciones
(factory relays) and Comedor (relay 1 modified to a dry contact).

- **Firmware model** `SONOFF_DUAL_R3_LITE_THERMOSTAT`
- **Hardware** ESP32. SONOFF Dual R3 Lite, factory or modified (see [Units](#units)).
- **Arduino build** [`esp32dev`](platformio.ini), configured version [`v1.2.4`](platformio.ini)

**Registry and broker snapshot** 28 December 2026, 21:36 CET.

| Location | DB room | DB display name | Registered sensors | Reported firmware | Arduino lib | OTA target | MQTT |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Teruel | Habitacion | `a4c049e8-1f84` | Habitaciones (thermostat) | `v1.2.4` via MQTT | `1.3.1` | `v1.2.4` | Connected |
| Teruel | Comedor | `1067661a-d6b8` | Comedor (thermostat) | `v1.2.4` via MQTT | `1.3.1` | `v1.2.4` | Connected |

| Unit | Device ID | Sensor ID | In service since | Heating on / off, relative to setpoint |
| --- | --- | --- | --- | --- |
| Habitaciones | `c4dd7c049d5d4bfb8158cc108b7bc05f` | `a4c049e8-1f84_Thermostat` | 28 December 2026 | -0.4 / 0.0 °C |
| Comedor | `e7da1c4c5c30470291606c3eb4ad7e2f` | `1067661a-d6b8_Thermostat` | 27 December 2026 | -0.8 / -0.3 °C |

The on/off offsets are cloud settings, as they were on 28 December 2026.

These units replaced the [ESP32 bedrooms thermostat](../IotCloud_thermostat/README.md) and the [Espruino Comedor thermostat](../docs/legacy-devices/README.md#retired-teruel-comedor-thermostat). The temperature, heating and on/off history of the old units now belongs to the new sensor IDs.

Device `af5da09e52bb4a57a531c61c1c9a7897` was a short-lived registration of the Habitaciones unit. It was deleted and is not a separate device.

[Device inventory index](../README.md#device-inventory)

Thermostat on a Sonoff Dual R3 Lite (ESP32), with a DS18B20 probe.

## Units

Both units run the same firmware. Relay 1 (GPIO27) is the heating output, relay 2
(GPIO14) is held low, and inputs S1/S2 (GPIO32/33) are not used.

| Unit | Relays | Heating output | Notes |
|------|--------|----------------|-------|
| Habitaciones | Both, as from factory | OUT1, switches the boiler's own 230 V **live** (not a dry contact). Planned wiring, not yet verified on site | ESP32-D0WD-V3. Input S2 is dead (internal diode). TX2 pad torn off, see below |
| Comedor | Relay 2 removed | Relay 1 as a **dry contact**: OUT1 and OUT2 close when heating is on | Inputs S1 and S2 are both dead. The relay mod was not really necessary |

**Habitaciones TX2 joint:** the TX2 pad tore off. The probe's data wire is
soldered to the next point on the same line, so treat that joint as fragile.

### Still to confirm on site (Habitaciones)

- [ ] It is connected to the boiler, and the relay starts and stops it.
- [ ] Which circuit its neutral comes from.
- [ ] The TX2 joint is secured and the probe is fully insulated.
- [ ] It runs 3-4 days without a "Power On" restart.

## Wiring the boiler

The boiler cable has three wires: 230 V live, neutral and a return. The boiler
calls for heat when the return gets 230 V, so the factory relay configuration
works as is and no dry contact is needed:

| Boiler wire | Dual R3 Lite (factory relays) |
|-------------|-------------------------------|
| Live (230 V) | L input |
| Neutral | N input |
| Return | OUT1 (relay 1) |

This is why the dry-contact mod on the Comedor unit was not really necessary. Do
not use the factory configuration with a boiler that expects a dry contact: OUT1
would put 230 V on its input.

## Wiring the DS18B20

| DS18B20 | Board |
|---------|-------|
| VDD (red) | 3V3 |
| GND (black) | GND |
| DATA (yellow) | **TX2** pad (GPIO17, the same pad the Madrid presence sensor uses) |

A **4.7 kΩ pull-up resistor between DATA (TX2) and 3V3 is required**. Use a
sealed (stainless/waterproof) probe and put it **outside** the enclosure: the
ESP32, power supply and relay heat the inside and skew the reading.

**Mains warning:** the Dual R3 Lite's low-voltage GND is probably not isolated
from mains (not verified). Treat the probe and all low-voltage wiring as live at
230 V, use an insulated probe, and never connect USB or a serial adapter while
the board is on mains.

To change the pin, edit `ONE_WIRE_BUS` in
`src/IotCloud_sonoff_dual_r3_lite_thermostat.cpp`.

## Behaviour

- Same thermostat logic as `IotCloud_thermostat` (setpoint and hysteresis come
  from the cloud), but the relay is **active-high**, as on all Sonoff relays.
- Heating is off at boot. If the connection is lost while heating it is
  switched off after 30 minutes, and the device restarts after 15 minutes
  without connectivity.
- Default partitions (OTA slot 1.25 MB; the image is about 1.23 MB).

## Build and flash

```sh
pio run -e esp32dev -t upload
```

Then provision with the usual IotCloud setup flow.
