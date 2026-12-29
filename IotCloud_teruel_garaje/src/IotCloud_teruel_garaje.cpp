#include <Arduino.h>
#include <Ticker.h>
#include <iotcloud.h>
#include <sensors/toggle.h>

namespace
{
constexpr uint8_t GARAJE_RELAY_PIN = D2; // GPIO4
constexpr uint8_t JARDIN_RELAY_PIN = D1; // GPIO5
constexpr uint32_t GARAJE_PULSE_TIME_MS = 400;
constexpr uint32_t JARDIN_PULSE_TIME_MS = 600;
constexpr uint32_t OFFLINE_RESTART_TIMEOUT_MS = 15UL * 60UL * 1000UL;
constexpr char SENSOR_METADATA[] = "{\"bidirectional\":false}";

class ActiveLowMomentaryRelay : public Toggle
{
public:
    ActiveLowMomentaryRelay(
        const char *sensor_id,
        const char *sensor_name,
        uint8_t relay_pin,
        uint32_t pulse_time_ms)
        : Toggle(sensor_id, sensor_name, SENSOR_METADATA),
          _relay_pin(relay_pin),
          _pulse_time_ms(pulse_time_ms)
    {
        release_relay();
    }

protected:
    void set_toggle_state(ToggleState toggle_state) override
    {
        if (toggle_state == ToggleState::INACTIVE || _active)
        {
            return;
        }

        _active = true;
        activate_relay();
        // Release from a hardware/SYS Ticker so blocking network I/O or OTA
        // traffic in loop() cannot stretch the relay pulse.
        _release_ticker.once_ms(_pulse_time_ms, &ActiveLowMomentaryRelay::on_pulse_expired, this);
    }

private:
    static void on_pulse_expired(ActiveLowMomentaryRelay *self)
    {
        self->release_relay();
        self->_active = false;
    }

    // Match the legacy Espruino opendrain_pullup idle-HIGH behavior with no LOW
    // glitch during initialization or release.
    void release_relay()
    {
        digitalWrite(_relay_pin, HIGH);
        pinMode(_relay_pin, INPUT_PULLUP);
    }

    void activate_relay()
    {
        digitalWrite(_relay_pin, LOW);
        pinMode(_relay_pin, OUTPUT_OPEN_DRAIN);
    }

    const uint8_t _relay_pin;
    const uint32_t _pulse_time_ms;
    Ticker _release_ticker;
    volatile bool _active = false;
};

Device device(IOTCLOUD_FW_VERSION, IOTCLOUD_MODEL_NUM);
} // namespace

void setup()
{
    Serial.begin(115200);

    static ActiveLowMomentaryRelay garaje(
        "garaje",
        "Garaje",
        GARAJE_RELAY_PIN,
        GARAJE_PULSE_TIME_MS);
    static ActiveLowMomentaryRelay jardin(
        "jardin",
        "Jardin",
        JARDIN_RELAY_PIN,
        JARDIN_PULSE_TIME_MS);

    device.add_sensor(&garaje);
    device.add_sensor(&jardin);
    iotcloud_setup(&device, OFFLINE_RESTART_TIMEOUT_MS);
}

void loop()
{
    iotcloud_loop();
}
