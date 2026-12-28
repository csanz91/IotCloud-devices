# IotCloud_sonoff_dual_r3_lite_thermostat

## Device inventory

DS18B20 thermostat with relay 1 as the heating output. Two units: Habitaciones
(factory relays) and Comedor (relay 1 modified to a dry contact).

- **Firmware model** `SONOFF_DUAL_R3_LITE_THERMOSTAT`
- **Hardware** ESP32. SONOFF Dual R3 Lite, factory or modified (see [Units](#units)).
- **Arduino build** [`esp32dev`](platformio.ini), configured version [`v1.2.1`](platformio.ini)

**Registry and broker snapshot** 19 November 2026, 09:01 CET.

No matching database record or MQTT model announcement was found. The OTA server has seven images. The latest image and the registered release are both `v1.2.1`.

[Device inventory index](../README.md#device-inventory)

Thermostat on a Sonoff Dual R3 Lite (ESP32), with a DS18B20 probe.

## Units

Both units run the same firmware. Relay 1 (GPIO27) is the heating output, relay 2
(GPIO14) is held low, and inputs S1/S2 (GPIO32/33) are not used.

| Unit | Relays | Heating output | Notes |
|------|--------|----------------|-------|
| Habitaciones | Both, as from factory | OUT1, switches **mains live** (not a dry contact) | Input S2 is dead (internal diode) |
| Comedor | Relay 2 removed | Relay 1 as a **dry contact**: OUT1 and OUT2 close when heating is on | Inputs S1 and S2 are both dead. The relay mod was not really necessary |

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
from mains. Treat the sensor lead as live, use an insulated probe, and never
connect a USB-serial adapter while the board is on mains.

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
