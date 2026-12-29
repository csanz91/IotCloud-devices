#include <Arduino.h>
#include <Wire.h>
#include <iotcloud.h>
#include <sensors/analog.h>

namespace
{
constexpr uint8_t I2C_SCL_PIN = D1; // GPIO5
constexpr uint8_t I2C_SDA_PIN = D2; // GPIO4

constexpr uint8_t SHT2X_ADDR = 0x40;
constexpr uint8_t SHT2X_CMD_TEMP_NOHOLD = 0xF3;
constexpr uint8_t SHT2X_CMD_RH_NOHOLD = 0xF5;

constexpr uint32_t REPORT_PERIOD_MS = 30000;
constexpr uint32_t OFFLINE_RESTART_TIMEOUT_MS = 15UL * 60UL * 1000UL;

constexpr char TEMP_METADATA[] = "{\"engUnits\":\"\\u00b0C\",\"stringFormat\":\"#0.0\"}";
constexpr char HUM_METADATA[] = "{\"engUnits\":\"%\",\"stringFormat\":\"#0.0\"}";

// Sensirion SHT2x/HTU21D CRC-8 (polynomial 0x31, init 0x00)
uint8_t sht2x_crc8(uint8_t b0, uint8_t b1)
{
    uint8_t crc = 0;
    const uint8_t bytes[2] = {b0, b1};
    for (uint8_t b : bytes)
    {
        crc ^= b;
        for (int bit = 0; bit < 8; ++bit)
        {
            if (crc & 0x80)
            {
                crc = static_cast<uint8_t>((crc << 1) ^ 0x31);
            }
            else
            {
                crc = static_cast<uint8_t>(crc << 1);
            }
        }
    }
    return crc;
}

bool sht2x_read_raw(uint8_t cmd, uint16_t &raw_out)
{
    Wire.beginTransmission(SHT2X_ADDR);
    Wire.write(cmd);
    if (Wire.endTransmission() != 0)
    {
        return false;
    }

    // No-hold master mode: poll until the sensor ACKs with 3 bytes (up to 100 ms).
    for (int attempt = 0; attempt < 10; ++attempt)
    {
        delay(10);
        if (Wire.requestFrom(static_cast<int>(SHT2X_ADDR), 3) == 3)
        {
            const uint8_t msb = Wire.read();
            const uint8_t lsb = Wire.read();
            const uint8_t crc = Wire.read();
            if (sht2x_crc8(msb, lsb) != crc)
            {
                return false;
            }
            const uint16_t raw = (static_cast<uint16_t>(msb) << 8) | (lsb & 0xFC);
            if (raw == 0)
            {
                return false;
            }
            raw_out = raw;
            return true;
        }
    }
    return false;
}

class Sht2xTemperatureSensor : public AnalogSensor
{
public:
    Sht2xTemperatureSensor()
        : AnalogSensor("001_T", "Temperature", REPORT_PERIOD_MS, 1, true, "analog", TEMP_METADATA, 0.1F)
    {
    }

protected:
    void get_value() override
    {
        uint16_t raw = 0;
        if (!sht2x_read_raw(SHT2X_CMD_TEMP_NOHOLD, raw))
        {
            IOTCLOUD_LOG_PRINTLN(F("SHT2x temperature read failed"));
            return;
        }
        const float temp = -46.85F + (175.72F / 65536.0F) * static_cast<float>(raw);
        if (temp >= -40.0F && temp <= 85.0F)
        {
            set_value(temp);
        }
    }
};

class Sht2xHumiditySensor : public AnalogSensor
{
public:
    Sht2xHumiditySensor()
        : AnalogSensor("001_H", "Humidity", REPORT_PERIOD_MS, 1, true, "analog", HUM_METADATA, 0.1F)
    {
    }

protected:
    void get_value() override
    {
        uint16_t raw = 0;
        if (!sht2x_read_raw(SHT2X_CMD_RH_NOHOLD, raw))
        {
            IOTCLOUD_LOG_PRINTLN(F("SHT2x humidity read failed"));
            return;
        }
        float rh = -6.0F + (125.0F / 65536.0F) * static_cast<float>(raw);
        if (rh < 0.0F)
            rh = 0.0F;
        if (rh > 100.0F)
            rh = 100.0F;
        set_value(rh);
    }
};

Device device(IOTCLOUD_FW_VERSION, IOTCLOUD_MODEL_NUM);
} // namespace

void setup()
{
    Serial.begin(115200);

    Wire.begin(I2C_SDA_PIN, I2C_SCL_PIN);
    Wire.setClock(100000);

    static Sht2xHumiditySensor humidity_sensor;
    static Sht2xTemperatureSensor temperature_sensor;

    device.add_sensor(&humidity_sensor);
    device.add_sensor(&temperature_sensor);
    iotcloud_setup(&device, OFFLINE_RESTART_TIMEOUT_MS);
}

void loop()
{
    iotcloud_loop();
}
