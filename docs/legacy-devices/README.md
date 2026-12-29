# Legacy and unmatched firmware devices

**Registry and broker snapshot** 19 November 2026, 07:10 CET.

The Espruino script names below refer to the sibling `espruino/projects/` checkout. All four formerly active Espruino devices were migrated to Arduino (`IotCloud-arduino-lib` `1.4.0`) on 29 December 2026; only Sebastian (`CHASQUI`, maintained in a separate repository) remains unmatched in this repo.

## Migrated Madrid Salon light relay

Migrated from Espruino `2v01` (`shelly_salorn.js` on a Shelly 1 with ESP8266EX + 2 MB Winbond W25Q16 flash running the 1 MB `DOUT` layout) to Arduino ([`IotCloud_shelly1`](../../IotCloud_shelly1/README), model `SHELLY1`, `v1.1.0`, library `1.4.0`) via remote Wi-Fi OTA (`tools/espruino_to_arduino_ota.py --flash-mb 1`) on 29 December 2026. Preserves sensor `b4e62d55-444c_switch` and ports the GPIO5 mains-noise burst detection onto an `IRAM_ATTR` interrupt + 10 ms `Ticker`.

## Migrated Teruel garage and garden gate

Migrated from Espruino (`puerta_dentro.js`) to Arduino ([`IotCloud_teruel_garaje`](../../IotCloud_teruel_garaje/README.md), model `TERUEL_GARAJE`, `v1.0.0`, library `1.4.0`) via Wi-Fi OTA on 29 December 2026. The `legacy_toggle` flag was removed from `18fe349b-1e5b_garaje` and `18fe349b-1e5b_jardin` so both now use standard `aux/setToggle`.

## Madrid Sebastian voice assistant

Seeed ReSpeaker XVF3800 with a XIAO ESP32-S3. It runs the Chasqui voice firmware, model `CHASQUI`, which is kept in a separate repository. The device was registered on 27 November 2026. The row below is from 28 December 2026, 21:39 CET.

| Location | DB room | DB display name | Registered sensors | Reported firmware | Arduino lib | OTA target | MQTT |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Madrid | Unassigned | `Sebastian` | Altavoz (speaker) | `v1.0.17` in DB | `1.3.0` | `v1.0.17` | Offline |

## Migrated Teruel outdoor weather station

Migrated from Espruino (`estacion_mete.js` on a 4 MB NodeMCU ESP8266) to Arduino ([`IotCloud_teruel_weather`](../../IotCloud_teruel_weather/README.md), model `TERUEL_WEATHER`, `v1.0.0`, library `1.4.0`) on 29 December 2026. Publishes SHT2x temperature (`5ccf7fd3-d9f8_001_T`) and humidity (`5ccf7fd3-d9f8_001_H`); the retired rain totalizer (`001_Tot`) was removed from firmware.

## Migrated Teruel Atico thermostat

Migrated from Espruino (`termostato_atico.js` on a 4 MB NodeMCU ESP8266 with SONOFF SI7021 on `D1`/GPIO5 and heating relay on `D2`/GPIO4) to Arduino ([`IotCloud_teruel_atico_thermostat`](../../IotCloud_teruel_atico_thermostat/README.md), model `TERUEL_ATICO_THERMOSTAT`, `v1.0.0`, library `1.4.0`) on 29 December 2026.

## Retired Teruel Comedor thermostat

Legacy Espruino ESP8266 thermostat `5ccf7f2c-eaad`, replaced in December 2026 by a [SONOFF Dual R3 Lite thermostat](../../IotCloud_sonoff_dual_r3_lite_thermostat/README.md). Its device ID was `5c2768809a0b2d017524373d` and its sensor `5ccf7f2c-eaad_Thermostat`. The last reading was on 27 December 2026, 09:51 UTC, and its history now belongs to `1067661a-d6b8_Thermostat`. It was no longer in the device registry on 28 December 2026. The Espruino Comedor provisioning file identified the device. The exact board vendor and loaded JS revision are unverified. The Espruino repository contains an ESP8266 thermostat implementation in `termostato3.js`.

## Retired Teruel LD2410 devices

The database records for `bcddc224-8933` and `bcddc29e-1200` were removed on 19 November 2026. Both last reported `ESP8266_LD2410_TERUEL` firmware `v1.0.2`, and their latest recorded status events before deletion were from 30 December 2025. Both retained MQTT model messages were still visible after deletion. Neither device had a connected broker session.

[Device inventory index](../../README.md#device-inventory)
