#include "blind_position.h"

#include <math.h>
#include <stdlib.h>
#include <string.h>

int BlindPosition::rounded() const
{
    return static_cast<int>(lroundf(_percent));
}

void BlindPosition::set(float percent)
{
    if (percent < 0.0f)
    {
        percent = 0.0f;
    }
    else if (percent > 100.0f)
    {
        percent = 100.0f;
    }
    _percent = percent;
    _known = true;
}

void BlindPosition::moved(bool opening, uint32_t elapsed_ms, uint32_t full_time_ms, uint32_t end_stop_time_ms)
{
    if (elapsed_ms >= end_stop_time_ms)
    {
        set(opening ? 100.0f : 0.0f);
        return;
    }

    if (!_known || full_time_ms == 0)
    {
        return;
    }

    float travelled = 100.0f * elapsed_ms / full_time_ms;
    set(opening ? _percent + travelled : _percent - travelled);
}

bool BlindPosition::parse(const char *payload, float *percent)
{
    // strtof() also takes hexadecimal, "inf" and "nan": allow decimals only.
    if (payload[0] == '\0' || strspn(payload, "0123456789.+-eE") != strlen(payload))
    {
        return false;
    }

    char *end = nullptr;
    float parsed = strtof(payload, &end);
    if (end == payload || *end != '\0' || !(parsed >= 0.0f && parsed <= 100.0f))
    {
        return false;
    }

    *percent = parsed;
    return true;
}
