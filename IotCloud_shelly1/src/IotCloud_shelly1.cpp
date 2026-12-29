#include <Arduino.h>
#include <iotcloud.h>

#include "generic_switch.h"

namespace
{
constexpr uint8_t RELAY_PIN = 4;
constexpr uint8_t SWITCH_PIN = 5;
constexpr uint8_t UNUSED_RESET_PIN = 14;
constexpr unsigned long OFFLINE_RESTART_TIMEOUT_MS = 15UL * 60UL * 1000UL;

Device my_device(IOTCLOUD_FW_VERSION, IOTCLOUD_MODEL_NUM);
} // namespace

void setup()
{
    Serial.begin(115200);

    my_device.add_sensor(
        new GENERIC_TOOGLE("switch", "Salon", RELAY_PIN, SWITCH_PIN));
    iotcloud_setup(&my_device, OFFLINE_RESTART_TIMEOUT_MS);

    // Shelly 1 has no physical factory-reset button (GPIO14 is unconnected).
    // Drive the configured reset pin strongly HIGH after iotcloud_setup() so
    // detect_reset_request() cannot falsely wipe credentials after a >5 s
    // network outage block (remote MQTT `reset` remains available).
    digitalWrite(UNUSED_RESET_PIN, HIGH);
    pinMode(UNUSED_RESET_PIN, OUTPUT);
}

void loop()
{
    iotcloud_loop();
}
