# Teruel outdoor weather station

## Device inventory

Outdoor temperature and humidity sensor.

- **Firmware model** `TERUEL_WEATHER`
- **Hardware** ESP8266. Custom NodeMCU (4 MB flash).
- **Arduino build** [`nodemcuv2`](platformio.ini), configured version [`v1.0.0`](platformio.ini)

| Location | DB room | DB display name | Registered sensors |
| --- | --- | --- | --- |
| Teruel | Terraza | `5ccf7fd3-d9f8` | Hum. Ext (`001_H`), Temp. Ext (`001_T`) |

## Pin mapping

- `D1` (GPIO5): I2C SCL (SHT2x at `0x40`)
- `D2` (GPIO4): I2C SDA (SHT2x at `0x40`)
- `D3` (GPIO0): IotCloud factory reset button (`INPUT_PULLUP`)
- `D0` (GPIO16): status LED

The legacy rain totalizer (`001_Tot`) was retired and is omitted from this firmware.

The firmware restarts after 15 minutes without IotCloud connectivity.

[Device inventory index](../README.md#device-inventory)
