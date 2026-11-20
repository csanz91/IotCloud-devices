#include "seven_seg_clock.h"

const uint8_t Seven_Seg_Clock::char0[] = {4, 7, 10, 255};
const uint8_t Seven_Seg_Clock::char1[] = {0, 1, 3, 4, 6, 7, 9, 10, 12, 13, 255};
const uint8_t Seven_Seg_Clock::char2[] = {3, 4, 10, 11, 255};
const uint8_t Seven_Seg_Clock::char3[] = {3, 4, 9, 10, 255};
const uint8_t Seven_Seg_Clock::char4[] = {1, 4, 9, 10, 12, 13, 255};
const uint8_t Seven_Seg_Clock::char5[] = {4, 5, 9, 10, 255};
const uint8_t Seven_Seg_Clock::char6[] = {4, 5, 10, 255};
const uint8_t Seven_Seg_Clock::char7[] = {3, 4, 6, 7, 9, 10, 12, 13, 255};
const uint8_t Seven_Seg_Clock::char8[] = {4, 10, 255};
const uint8_t Seven_Seg_Clock::char9[] = {4, 9, 10, 12, 13, 255};

const uint8_t *Seven_Seg_Clock::_chars[10] = {char0, char1, char2, char3, char4, char5, char6, char7, char8, char9};

namespace
{
constexpr char CLOCK_METADATA[] =
    R"({"settings":[)"
    R"({"name":"Initial Brightness","description":"Brightness for the device with the ON state.","endpoint":"initialBrightness","actionType":"floatpar","value":0.5,"limits":{"hi":1.0,"lo":0.0}},)"
    R"({"name":"Light style","description":"0 Rainbow, 1 Matrix, 2 Flame, 3 Chime","endpoint":"lightStyle","actionType":"intpar","value":0,"limits":{"lo":0,"hi":3}}]})";

// No pinks or purples. Effects need real contrast between bright and dim pixels
// to be visible on a 12 x 5 face, but the dimmest level still has to stay readable.
const CRGBPalette16 rainbow = RainbowColors_p;
const CRGBPalette16 flame(CRGB(170, 12, 0), CRGB(255, 55, 0),
                          CRGB(255, 140, 0), CRGB(255, 230, 60));

constexpr CRGB CHIME_AMBER(255, 140, 10);
constexpr CRGB CHIME_GLOW(255, 240, 170);
constexpr uint16_t CHIME_DURATION_MS = 2200;
}

Seven_Seg_Clock::Seven_Seg_Clock(
    const char *sensor_id,
    const char *sensor_name) : LedSensor(sensor_id, sensor_name, "led", CLOCK_METADATA)
{
    FastLED.addLeds<WS2811, _data_pin, GRB>(_leds, _num_leds)
        .setCorrection(Typical8mmPixel);
    FastLED.clear();
    FastLED.show();
}

void Seven_Seg_Clock::init(char *mqtt_header, EspMQTTClient *mqtt_client)
{
    LedSensor::init(mqtt_header, mqtt_client);

    char topic[128];
    construct_topic(topic, sizeof(topic), "aux/lightStyle");
    mqtt_client->subscribe(topic, [this](const String &payload) {
        // Saved numeric settings can arrive as either 2 or 2.0.
        String value = payload;
        value.trim();
        char *end;
        const double id = strtod(value.c_str(), &end);
        if (end == value.c_str() + value.length() && end != value.c_str() &&
            id >= 0 && id < static_cast<int>(Style::Count) && id == static_cast<int>(id))
        {
            _style = static_cast<Style>(static_cast<int>(id));
        }
    });
}

CRGB Seven_Seg_Clock::pixel_color(uint8_t pixel, uint8_t x, uint8_t y, uint32_t now_ms) const
{
    switch (_style)
    {
    case Style::Matrix:
    {
        // Green rain falling down each column at its own speed. A bright head leaves a
        // fading trail, then a short gap before the next drop; the trail never goes fully dark.
        constexpr int cycle = 8; // 5 rows plus a gap
        const int step_ms = 110 + (x * 37 % 5) * 35;
        const int head = (now_ms / step_ms + x * 5) % cycle;
        const int behind = (head - y + cycle) % cycle; // 0 = head, grows up the column
        switch (behind)
        {
        case 0:
            return CRGB(190, 255, 190);
        case 1:
            return CRGB(0, 255, 70);
        case 2:
            return CRGB(0, 200, 50);
        case 3:
            return CRGB(0, 140, 35);
        default:
            return CRGB(0, 85, 22);
        }
    }
    case Style::Flame:
    {
        // Flickering flames that rise from the bottom row, hotter low and cooler high.
        const int n = inoise8(x * 60, y * 85 + now_ms / 5, static_cast<uint16_t>(now_ms / 18));
        const uint8_t v = constrain((n - 60) * 255 / 120, 0, 255);
        const uint8_t heat = qadd8(scale8(v, 205), y * 12);
        return ColorFromPalette(flame, heat, 100 + scale8(heat, 155));
    }
    case Style::Chime:
    {
        // Amber with a soft brightness wave rolling across the digits; every 10 seconds a
        // bright glow sweeps left to right.
        CRGB base = CHIME_AMBER;
        base.nscale8_video(110 + scale8(sin8(x * 24 + now_ms / 14), 145));
        if (!_chime_active)
            return base;
        const int32_t elapsed = now_ms - _chime_start_ms;
        const int32_t center = -64 + elapsed * 384 / CHIME_DURATION_MS; // 1/16 columns
        const int32_t distance = abs(x * 16 - center);
        if (distance >= 56)
            return base;
        const uint8_t strength = ease8InOutQuad(255 - distance * 255 / 56);
        return blend(base, CHIME_GLOW, strength);
    }
    case Style::Rainbow:
    default:
        return ColorFromPalette(rainbow, now_ms / 70 + pixel);
    }
}

void Seven_Seg_Clock::draw_time(const tm &local, uint32_t now_ms)
{
    // Pixel 0 is in the leftmost digit (tens of hours).
    const int digits[] = {local.tm_hour / 10, local.tm_hour % 10,
                          local.tm_min / 10, local.tm_min % 10};
    for (int digit = 0; digit < _digit_count; ++digit)
    {
        const int first = digit * _leds_per_digit;
        const uint8_t *unlit = _chars[digits[digit]];
        for (int offset = 0; offset < _leds_per_digit; ++offset)
        {
            if (offset == *unlit)
            {
                _leds[first + offset] = CRGB::Black;
                ++unlit;
            }
            else
            {
                const uint8_t x = digit * (_digit_columns + _digit_gap) + offset % _digit_columns;
                const uint8_t y = offset / _digit_columns;
                _leds[first + offset] = pixel_color(first + offset, x, y, now_ms);
            }
        }
    }
}

void Seven_Seg_Clock::loop()
{
    if (!state)
    {
        if (_display_lit)
        {
            FastLED.clear();
            FastLED.show();
            _display_lit = false;
        }
        return;
    }

    const uint32_t now_ms = millis();
    if (_display_lit && now_ms - _last_frame_ms < 35)
        return;

    const time_t now = time(nullptr);
    tm local;
    if (!localtime_r(&now, &local))
        return;

    const int tick = local.tm_min * 6 + local.tm_sec / 10;
    if (tick != _last_tick)
    {
        // Skip the very first reading after boot; only real 10-second ticks chime.
        _chime_active = _last_tick >= 0;
        _chime_start_ms = now_ms;
        _last_tick = tick;
    }
    if (_chime_active && now_ms - _chime_start_ms >= CHIME_DURATION_MS)
        _chime_active = false;

    draw_time(local, now_ms);
    FastLED.show(static_cast<uint8_t>(_brightness * 255));
    _last_frame_ms = now_ms;
    _display_lit = true;
}
