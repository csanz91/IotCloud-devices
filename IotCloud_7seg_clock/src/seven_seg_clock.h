#ifndef _Seven_Seg_Clock
#define _Seven_Seg_Clock

#include "FastLED.h"
#include <sensors/led.h>

class Seven_Seg_Clock : public LedSensor
{

    static constexpr int _data_pin = D1; // raw GPIO5; FastLED uses raw GPIO numbering
    static constexpr int _digit_count = 4;
    static constexpr int _leds_per_digit = 15;
    static constexpr int _num_leds = _digit_count * _leds_per_digit;

private:
    CRGBArray<_num_leds> _leds;
    // Each digit is a 3-column x 5-row grid, filled row by row (pixel = row * 3 + column).
    static constexpr int _digit_columns = 3;
    static constexpr int _digit_rows = 5;
    static constexpr int _digit_gap = 1; // virtual blank column between digits, for smooth sweeps

    enum class Style : uint8_t { Rainbow, Matrix, Flame, Chime, Count };
    Style _style = Style::Rainbow;
    uint32_t _last_frame_ms = 0;
    bool _display_lit = false;
    int _last_tick = -1;
    uint32_t _chime_start_ms = 0;
    bool _chime_active = false;

    static const uint8_t char0[];
    static const uint8_t char1[];
    static const uint8_t char2[];
    static const uint8_t char3[];
    static const uint8_t char4[];
    static const uint8_t char5[];
    static const uint8_t char6[];
    static const uint8_t char7[];
    static const uint8_t char8[];
    static const uint8_t char9[];

    static const uint8_t *_chars[10];

    CRGB pixel_color(uint8_t pixel, uint8_t x, uint8_t y, uint32_t now_ms) const;
    void draw_time(const tm &local, uint32_t now_ms);

public:
    Seven_Seg_Clock(
        const char *sensor_id,
        const char *sensor_name);
    void init(char *mqtt_header, EspMQTTClient *mqtt_client) override;
    void loop() override;
};

#endif // _Seven_Seg_Clock
