# Seven-segment LED clock

## Device inventory

Four-digit addressable LED clock with NTP synchronization and selectable light styles.

- **Firmware model** `7SEG_CLOCK`
- **Hardware** ESP8266. Custom NodeMCU build. Board vendor unknown.
- **Arduino build** [`nodemcuv2`](platformio.ini)

## Light styles

Open the Clock sensor’s settings, choose a **Light style** number and tap **Save**. The current Android app shows the style names below the slider. All styles follow the clock’s brightness and power controls.

| Value | Style | Appearance |
| --- | --- | --- |
| 0 | Rainbow | The original slowly cycling rainbow. This is the default. It ignores the chosen colour. |
| 1 | Chime | The chosen colour with a soft brightness wave rolling across the digits. Every 10 seconds a brighter, whiter glow sweeps left to right. |
| 2 | Heartbeat | A calm, slow pulse in the chosen colour, 50 beats a minute. Each beat swells gently from the centre of the face outwards, a little stronger in the middle, then the whole face fades back smoothly. |
| 3 | Scanner | A soft bright bar sweeps from side to side over dimmed digits, spilling into the neighbouring pixels and leaving a fading trail behind it. |

When a digit changes, it rolls like a drum. The old digit leaves through the bottom as the new one drops in from the top, speeding up and slowing down over 0.9 seconds and crossfading between rows. When several digits change together (09:59 to 10:00), each digit to the left starts 0.11 seconds later, like an odometer. It applies to every style, and the first time shown after boot or after switching on appears without a roll. The timing is `ROLL_DURATION_MS` and `ROLL_STAGGER_MS` in [`seven_seg_clock.cpp`](src/seven_seg_clock.cpp).

Each digit is a 3 × 5 grid of pixels filled row by row, so Chime, Heartbeat and Scanner work from each pixel's column and row on the face, not its position along the strip. Rainbow still runs along the strip as before.

The app saves the choice on the retained sensor topic `aux/lightStyle`, so the clock receives it again on reconnect. New registrations get the setting from the firmware during setup. For an already registered clock receiving an OTA update, merge the `lightStyle` entry from [the firmware metadata](src/seven_seg_clock.cpp) into the sensor’s existing `sensorMetadata.settings` array so the app can display it. Preserve the saved `initialBrightness` value.

### Colour

The clock registers as an `ledRGB` sensor, so the app shows a colour picker. Chime, Heartbeat and Scanner use the chosen colour, which is amber until one is picked. The app publishes the colour on the retained topic `aux/setColor` as `AARRGGBB` (alpha is ignored), and other clients can send `RRGGBB` or `#RRGGBB`. The clock echoes it on the retained topic `aux/color`. The colour is lost on reboot until the retained `aux/setColor` arrives again.

An already registered clock keeps its old sensor type, so change its `sensorType` from `led` to `ledRGB` in the database.

## LED wiring and FastLED pin numbering

- **LEDs** 60 WS2811 pixels (4 digits × 15), RGB order (firmware before v1.6.3 wrongly used GRB, which swapped red and green), data on NodeMCU pin **D1 (GPIO5)**.
- **Digit order** The strip runs left to right. At `10:46`, pixels 0–14 show `1`, 15–29 show `0`, 30–44 show `4`, and 45–59 show `6`.
- **Code** `_data_pin = D1` in [`seven_seg_clock.h`](src/seven_seg_clock.h). The Arduino `D1` constant expands to raw GPIO5, which matches FastLED's default raw GPIO numbering.
- **Don't use** `FASTLED_ESP8266_NODEMCU_PIN_ORDER` with bare numbers like `1`.

### Why the LEDs went dark (v1.4.1 to v1.4.4)

The code used to say `_data_pin = 1`, meaning NodeMCU label D1. That only works under FastLED's NodeMCU pin order:

- **v1.4.1 (first PlatformIO build)** FastLED turns on NodeMCU order only when the board defines `ARDUINO_ESP8266_NODEMCU`. PlatformIO's `nodemcuv2` defines `ARDUINO_ESP8266_NODEMCU_ESP12E`, so FastLED used raw numbering and drove GPIO1. That is the TX pin, which `Serial.begin()` takes. Dark.
- **v1.4.2** pinned FastLED 3.10.3. Still dark.
- **v1.4.3** added `-DFASTLED_ESP8266_NODEMCU_PIN_ORDER` (with FastLED 3.10.3). Worked.
- **v1.4.4** same flag with FastLED 3.10.9. Its ESP8266 bit-bang loop builds the GPIO mask from the bare template pin (`1u << pin` in `clockless_esp8266.cpp.hpp`) and ignores the NodeMCU mapping, so the data went to GPIO1 again.
- **v1.4.5** raw `D1` and no pin-order flag. Works on any FastLED version.

**Registry and broker snapshot** 19 November 2026, 09:01 CET.

| Location | DB room | DB display name | Registered sensors | Reported firmware | Arduino lib | OTA target | MQTT |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Madrid | Salon | `2cf43251-230e` | Clock (led/clock) | `v1.4.6` in DB | `1.3.0` | `v1.4.6` | Connected |

v1.4.3 restored the LEDs. v1.4.5 (latest FastLED, raw `D1`) was confirmed working, and v1.4.6 (same firmware with the IotCloud OTA memory fix) was installed over OTA on 19 November 2026.

[Device inventory index](../README.md#device-inventory)
