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
    R"({"name":"Light style","description":"0 Rainbow, 1 Chime, 2 Heartbeat, 3 Scanner","endpoint":"lightStyle","actionType":"intpar","value":0,"limits":{"lo":0,"hi":3}}]})";

const CRGBPalette16 rainbow = RainbowColors_p;

constexpr uint16_t CHIME_DURATION_MS = 2200;

// Face geometry in 1/16 columns: x runs 0..14 including the blank gaps between digits.
constexpr int FACE_LAST_X = 14;
constexpr int FACE_CENTER_X = FACE_LAST_X * 16 / 2; // the gap between hours and minutes
constexpr int FACE_CENTER_Y = 2;

// Heartbeat: a calm, slow pulse. Each beat swells from the centre of the face outwards, a
// little stronger in the middle, then the whole face fades back gently.
constexpr uint16_t HEARTBEAT_PERIOD_MS = 1200;  // 50 beats per minute, a resting heart
constexpr uint16_t HEARTBEAT_RISE_MS = 220;
constexpr uint16_t HEARTBEAT_FADE_MS = 750;
constexpr uint8_t HEARTBEAT_REST = 85;           // digit brightness between beats, out of 255
constexpr uint8_t HEARTBEAT_EDGE_STRENGTH = 150; // beat strength at the far edges (centre is 255)
constexpr uint8_t HEARTBEAT_WAVE_MS = 16;        // delay per column as the beat spreads out

// Scanner: a soft bright bar sweeps side to side, spilling into the neighbouring pixels and
// leaving a trail of where it has just been.
constexpr uint16_t SCANNER_SWEEP_MS = 1400;  // one pass in one direction
constexpr uint8_t SCANNER_REST = 70;         // digit brightness away from the bar, out of 255
constexpr int SCANNER_WIDTH = 36;            // half-width of the soft bar in 1/16 columns (~2 pixels)
constexpr uint8_t SCANNER_TRAIL_STEPS = 8;   // trail = the bar's last 8 positions...
constexpr uint8_t SCANNER_TRAIL_STEP_MS = 40; // ...sampled every 40 ms

// One beat, 0-255: a cosine rise then a longer cosine fade, so it starts and settles smoothly.
uint8_t beat_envelope(uint32_t t)
{
    if (t < HEARTBEAT_RISE_MS)
        return 255 - cos8(t * 128 / HEARTBEAT_RISE_MS);
    t -= HEARTBEAT_RISE_MS;
    if (t < HEARTBEAT_FADE_MS)
        return cos8(t * 128 / HEARTBEAT_FADE_MS);
    return 0;
}

// Bar position in 1/16 columns at time `ms`, slowing briefly at each end to turn round.
int scanner_position(uint32_t ms)
{
    const uint8_t phase = (ms % (2 * SCANNER_SWEEP_MS)) * 128 / SCANNER_SWEEP_MS;
    return quadwave8(phase) * FACE_LAST_X * 16 / 255;
}
// A changing digit rolls like a drum: the old one leaves the bottom as the new one drops in.
// The drum speeds up then slows down over 6 rows (5 rows plus the blank gap). Values were
// tuned on the real clock.
constexpr uint16_t ROLL_DURATION_MS = 900;
// When several digits change together (09:59 -> 10:00) each one to the left starts later.
constexpr uint16_t ROLL_STAGGER_MS = 110;
constexpr uint16_t FRAME_MS = 35;
constexpr uint16_t ROLL_FRAME_MS = 15;
}

Seven_Seg_Clock::Seven_Seg_Clock(
    const char *sensor_id,
    const char *sensor_name) : LedSensor(sensor_id, sensor_name, "ledRGB", CLOCK_METADATA)
{
    FastLED.addLeds<WS2811, _data_pin, RGB>(_leds, _num_leds)
        .setCorrection(Typical8mmPixel);
    FastLED.clear();
    FastLED.show();
}

void Seven_Seg_Clock::init(char *mqtt_header, EspMQTTClient *mqtt_client)
{
    LedSensor::init(mqtt_header, mqtt_client);

    char topic[128];
    construct_topic(topic, sizeof(topic), "aux/setColor");
    mqtt_client->subscribe(topic, [this](const String &payload) { set_color(payload); });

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

void Seven_Seg_Clock::set_color(const String &payload)
{
    // The app sends AARRGGBB (alpha first); other clients send RRGGBB or #RRGGBB.
    String hex = payload;
    hex.trim();
    if (hex.startsWith("#"))
        hex.remove(0, 1);
    if (hex.length() != 6 && hex.length() != 8)
        return;
    for (unsigned int i = 0; i < hex.length(); ++i)
    {
        if (!isxdigit(hex[i]))
            return;
    }
    const uint32_t rgb = strtoul(hex.c_str() + hex.length() - 6, nullptr, 16);
    _color = CRGB(rgb);

    // Echo the colour like RgbSensor does, so the app shows it.
    strlcpy(_color_text, hex.c_str(), sizeof(_color_text));
    char topic[128];
    construct_topic(topic, sizeof(topic), "aux/color");
    _mqtt_client->publish(topic, _color_text, true);
}

CRGB Seven_Seg_Clock::pixel_color(uint8_t pixel, uint8_t x, uint8_t y, uint32_t now_ms) const
{
    switch (_style)
    {
    case Style::Chime:
    {
        // The chosen colour with a soft brightness wave rolling across the digits; every
        // 10 seconds a glow (the colour washed towards white) sweeps left to right.
        CRGB base = _color;
        base.nscale8_video(110 + scale8(sin8(x * 24 + now_ms / 14), 145));
        if (!_chime_active)
            return base;
        const int32_t elapsed = now_ms - _chime_start_ms;
        const int32_t center = -64 + elapsed * 384 / CHIME_DURATION_MS; // 1/16 columns
        const int32_t distance = abs(x * 16 - center);
        if (distance >= 56)
            return base;
        const uint8_t strength = ease8InOutQuad(255 - distance * 255 / 56);
        return blend(base, blend(_color, CRGB::White, 170), strength);
    }
    case Style::Heartbeat:
    {
        // Distance from the centre in 1/16 columns (cheap octagonal approximation); rows
        // count 1.5 columns so the beat spreads as a wide oval.
        const int dx = abs(x * 16 - FACE_CENTER_X);
        const int dy = abs(y - FACE_CENTER_Y) * 24;
        const int distance = max(dx, dy) + min(dx, dy) / 2;
        constexpr int max_distance = FACE_CENTER_X + FACE_CENTER_Y * 24 / 2;

        // Pixels further out see the same beat a little later.
        const uint32_t delay = distance * HEARTBEAT_WAVE_MS / 16;
        const uint32_t t = (now_ms + HEARTBEAT_PERIOD_MS - delay) % HEARTBEAT_PERIOD_MS;
        const uint8_t strength = 255 - (255 - HEARTBEAT_EDGE_STRENGTH) * distance / max_distance;
        const uint8_t beat = scale8(beat_envelope(t), strength);

        // The centre flushes slightly whiter at the peak.
        CRGB color = blend(_color, CRGB::White, scale8(beat, scale8(strength, 80)));
        color.nscale8_video(lerp8by8(HEARTBEAT_REST, 255, beat));
        return color;
    }
    case Style::Scanner:
    {
        // Brightest where the bar is now, fading over where it was in the last few steps.
        uint8_t glow = 0;
        for (uint8_t step = 0; step < SCANNER_TRAIL_STEPS && glow < 255; ++step)
        {
            const int distance = abs(x * 16 - scanner_position(now_ms - step * SCANNER_TRAIL_STEP_MS));
            if (distance >= SCANNER_WIDTH)
                continue;
            const uint8_t closeness = 255 - distance * 255 / SCANNER_WIDTH;
            const uint8_t age = 255 - step * 255 / SCANNER_TRAIL_STEPS;
            glow = max(glow, scale8(closeness, age));
        }

        CRGB color = blend(_color, CRGB::White, scale8(glow, 140));
        color.nscale8_video(lerp8by8(SCANNER_REST, 255, glow));
        return color;
    }
    case Style::Rainbow:
    default:
        return ColorFromPalette(rainbow, now_ms / 70 + pixel);
    }
}

bool Seven_Seg_Clock::glyph_lit(int digit, int row, int col) const
{
    const uint8_t offset = row * _digit_columns + col;
    for (const uint8_t *unlit = _chars[digit]; *unlit != 255; ++unlit)
    {
        if (*unlit == offset)
            return false;
    }
    return true;
}

// Brightness (0-255) of the digit drum seen through the 5-row window at an integer position.
// Strip row 0..4 is the old digit, row -1 is a blank gap and row -6..-2 is the new digit.
uint8_t Seven_Seg_Clock::drum_level(int old_digit, int new_digit, int strip_row, int col) const
{
    if (strip_row >= 0 && strip_row < _digit_rows)
        return glyph_lit(old_digit, strip_row, col) ? 255 : 0;
    if (strip_row >= -(_digit_rows + 1) && strip_row <= -2)
        return glyph_lit(new_digit, strip_row + _digit_rows + 1, col) ? 255 : 0;
    return 0;
}

// Drum position in 1/256 rows after `elapsed` ms: 0 is the old digit, 6 rows is the new one.
// Eases in and out.
int Seven_Seg_Clock::roll_position(uint32_t elapsed)
{
    if (elapsed >= ROLL_DURATION_MS)
        return (_digit_rows + 1) * 256;
    const float rows = (_digit_rows + 1) * (1.0f - cosf(PI * elapsed / ROLL_DURATION_MS)) / 2.0f;
    return static_cast<int>(rows * 256.0f);
}

bool Seven_Seg_Clock::draw_time(const int (&digits)[_digit_count], uint32_t now_ms)
{
    // digits[0] is the leftmost digit (tens of hours); pixel 0 is in it.
    bool any_rolling = false;
    int changed_to_the_right = 0;
    for (int digit = _digit_count - 1; digit >= 0; --digit)
    {
        if (digits[digit] != _shown[digit])
        {
            // The first reading after boot (or after switching on) just appears, no roll.
            _rolling_from[digit] = _shown[digit];
            _roll_start_ms[digit] = now_ms + changed_to_the_right * ROLL_STAGGER_MS;
            _shown[digit] = digits[digit];
            if (_rolling_from[digit] >= 0)
                ++changed_to_the_right;
        }

        const int32_t elapsed = static_cast<int32_t>(now_ms - _roll_start_ms[digit]);
        const bool rolling = _rolling_from[digit] >= 0 && elapsed < ROLL_DURATION_MS;
        any_rolling |= rolling;

        // Whole-row step, and crossfade progress (0-255) towards the next row.
        int step = 0;
        uint8_t fade = 0;
        if (rolling && elapsed > 0)
        {
            const int position = roll_position(elapsed);
            step = position >> 8;
            fade = position & 255;
        }

        const int first = digit * _leds_per_digit;
        for (int offset = 0; offset < _leds_per_digit; ++offset)
        {
            const int col = offset % _digit_columns;
            const int row = offset / _digit_columns;

            uint8_t level;
            if (!rolling)
            {
                level = glyph_lit(digits[digit], row, col) ? 255 : 0;
            }
            else
            {
                const uint8_t now_level = drum_level(_rolling_from[digit], digits[digit], row - step, col);
                const uint8_t next_level = drum_level(_rolling_from[digit], digits[digit], row - step - 1, col);
                if (now_level == next_level || fade == 0)
                    level = now_level;
                else
                {
                    // Square the fade: LEDs look much brighter than their PWM value, so a linear
                    // fade would leave a hole looking lit for most of it.
                    const uint8_t t = now_level ? 255 - fade : fade;
                    level = scale8(t, t);
                }
            }

            if (level == 0)
            {
                _leds[first + offset] = CRGB::Black;
                continue;
            }
            const uint8_t x = digit * (_digit_columns + _digit_gap) + col;
            CRGB color = pixel_color(first + offset, x, row, now_ms);
            if (level < 255)
                color.nscale8(level);
            _leds[first + offset] = color;
        }
    }
    return any_rolling;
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
            for (int8_t &shown : _shown)
                shown = -1;
        }
        return;
    }

    const uint32_t now_ms = millis();
    if (_display_lit && now_ms - _last_frame_ms < (_rolling ? ROLL_FRAME_MS : FRAME_MS))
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

    const int digits[_digit_count] = {local.tm_hour / 10, local.tm_hour % 10,
                                      local.tm_min / 10, local.tm_min % 10};
    _rolling = draw_time(digits, now_ms);
    FastLED.show(static_cast<uint8_t>(_brightness * 255));
    _last_frame_ms = now_ms;
    _display_lit = true;
}
