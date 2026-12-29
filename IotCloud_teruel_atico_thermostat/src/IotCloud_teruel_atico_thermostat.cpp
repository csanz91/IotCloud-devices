#include <Arduino.h>
#include <cmath>
#include <iotcloud.h>
#include <sensors/thermostat.h>
#include <si7021_am2301.h>

namespace
{
constexpr uint8_t SENSOR_PIN = D1; // GPIO5 (SONOFF SI7021 1-wire data)
constexpr uint8_t RELAY_PIN = D2;  // GPIO4 (active-HIGH heating relay)

constexpr uint32_t REPORT_PERIOD_MS = 15000;
constexpr uint32_t SENSOR_STALE_TIMEOUT_MS = 5UL * 60UL * 1000UL;
constexpr uint8_t TEMPERATURE_DECIMALS = 1;
constexpr float FILTER_RATE_CHANGE = 0.05F;
constexpr uint32_t OFFLINE_RESTART_TIMEOUT_MS = 15UL * 60UL * 1000UL;

constexpr char THERMOSTAT_METADATA[] =
    "{\"engUnits\":\"\\u00b0C\",\"stringFormat\":\"#.0\"}";

class AticoSi7021Thermostat : public Thermostat
{
public:
    AticoSi7021Thermostat(
        const char *sensor_id,
        const char *sensor_name,
        uint8_t sensor_pin,
        uint8_t relay_pin)
        : Thermostat(
              sensor_id,
              sensor_name,
              REPORT_PERIOD_MS,
              TEMPERATURE_DECIMALS,
              true,
              "thermostat",
              THERMOSTAT_METADATA,
              FILTER_RATE_CHANGE),
          _relay_pin(relay_pin),
          _sensor(sensor_pin, SI7021_AM2301::SensorModel::SI7021)
    {
        digitalWrite(_relay_pin, LOW);
        pinMode(_relay_pin, OUTPUT);
    }

    void loop() override
    {
        Thermostat::loop();

        if (heating && is_sensor_stale())
        {
            IOTCLOUD_LOG_PRINTLN(F("SI7021 stale/unavailable while heating; turning heating off"));
            set_heating(false);
        }
    }

protected:
    void set_heating(bool new_heating_state) override
    {
        if (new_heating_state && is_sensor_stale())
        {
            IOTCLOUD_LOG_PRINTLN(F("Refusing heating ON: no recent valid SI7021 reading"));
            new_heating_state = false;
        }

        // Switch the physical relay before MQTT publish so a blocked network
        // write cannot delay turning heating off.
        digitalWrite(_relay_pin, new_heating_state ? HIGH : LOW);
        Thermostat::set_heating(new_heating_state);
    }

    void get_value() override
    {
        _sensor.read_values();
        const float temperature = _sensor.temperature;
        const float humidity = _sensor.humidity;

        if (!std::isnan(temperature) && !std::isinf(temperature) &&
            temperature >= -40.0F && temperature <= 85.0F)
        {
            _has_valid_reading = true;
            _last_valid_reading_ms = millis();
            set_value(temperature);
        }

        if (_mqtt_client && _mqtt_client->isConnected() &&
            !std::isnan(humidity) && !std::isinf(humidity) &&
            humidity >= 0.0F && humidity <= 100.0F)
        {
            char topic[128] = "";
            construct_topic(topic, sizeof(topic), "aux/humidity");
            char payload[16];
            dtostrf(humidity, 1, 1, payload);
            _mqtt_client->publish(topic, payload, true);
        }
    }

private:
    bool is_sensor_stale() const
    {
        return !_has_valid_reading ||
               (millis() - _last_valid_reading_ms >= SENSOR_STALE_TIMEOUT_MS);
    }

    const uint8_t _relay_pin;
    SI7021_AM2301 _sensor;
    bool _has_valid_reading = false;
    uint32_t _last_valid_reading_ms = 0;
};

Device device(IOTCLOUD_FW_VERSION, IOTCLOUD_MODEL_NUM);
} // namespace

void setup()
{
    Serial.begin(115200);

    static AticoSi7021Thermostat thermostat(
        "Thermostat",
        "Thermostat",
        SENSOR_PIN,
        RELAY_PIN);

    device.add_sensor(&thermostat);
    iotcloud_setup(&device, OFFLINE_RESTART_TIMEOUT_MS);
}

void loop()
{
    iotcloud_loop();
}
