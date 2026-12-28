#include <Arduino.h>
#include <iotcloud.h>

#include "ds18b20_thermostat.h"

namespace
{
// DS18B20 data pin: the TX2 pad (GPIO17), the same one the Madrid presence
// sensor uses. Wire 3V3, GND and DATA. A 4.7 kOhm pull-up resistor from DATA
// to 3V3 is required.
constexpr uint8_t ONE_WIRE_BUS = 17;
// Heating output: RELAY_1 (GPIO27). Relay 2 (GPIO14) is unused, and removed on
// the Comedor unit, so its driver is held low in setup().
constexpr uint8_t HEATING_RELAY_PIN = RELAY_1;
constexpr uint8_t UNUSED_RELAY_PIN = RELAY_2;
constexpr uint32_t OFFLINE_RESTART_TIMEOUT_MS = 15UL * 60UL * 1000UL;

Device device(IOTCLOUD_FW_VERSION, IOTCLOUD_MODEL_NUM);
} // namespace

void setup()
{
    Serial.begin(115200);

    // Keep the unused relay off. The S1/S2 inputs (GPIO32/33) are deliberately
    // left unused: both are dead on the Comedor unit, S2 on the Habitaciones one.
    pinMode(UNUSED_RELAY_PIN, OUTPUT);
    digitalWrite(UNUSED_RELAY_PIN, LOW);

    static IotCloudThermostatDs18b20 thermostat(
        "Thermostat",
        "Thermostat",
        ONE_WIRE_BUS,
        HEATING_RELAY_PIN);

    device.add_sensor(&thermostat);
    iotcloud_setup(&device, OFFLINE_RESTART_TIMEOUT_MS);
}

void loop()
{
    iotcloud_loop();
}
