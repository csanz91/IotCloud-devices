#pragma once

// Platform-independent position estimate for a time-driven blind (no Arduino
// includes), so it can be unit tested on the host with `pio test -e native`.
//
// 0 = fully closed, 100 = fully open. The position is unknown until it is set
// or a movement lasts long enough to guarantee an end stop.

#include <stdint.h>

class BlindPosition
{
public:
    bool known() const { return _known; }
    float percent() const { return _percent; }
    // Whole percentage, as published on MQTT.
    int rounded() const;

    void set(float percent);

    // Accounts for a finished movement. `full_time_ms` is the 0-100% travel
    // time used to interpolate; a movement of at least `end_stop_time_ms`
    // reaches the end stop from any starting position.
    void moved(bool opening, uint32_t elapsed_ms, uint32_t full_time_ms, uint32_t end_stop_time_ms);

    // Accepts a complete decimal number in [0, 100]. Rejects anything else and
    // leaves `percent` unchanged.
    static bool parse(const char *payload, float *percent);

private:
    bool _known = false;
    float _percent = 0.0f;
};
