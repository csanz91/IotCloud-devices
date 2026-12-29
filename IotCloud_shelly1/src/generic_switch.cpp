#include "generic_switch.h"

GENERIC_TOOGLE *GENERIC_TOOGLE::s_instance = nullptr;

GENERIC_TOOGLE::GENERIC_TOOGLE(
    const char *sensor_id,
    const char *sensor_name,
    const uint8_t relay_pin,
    const uint8_t switch_pin,
    const char *sensor_type,
    const char *sensor_sub_type)
    : SwitchSensor(sensor_id,
                   sensor_name,
                   sensor_type,
                   "{}",
                   sensor_sub_type),
      _relay_pin(relay_pin),
      _switch_pin(switch_pin)
{
    // Drive relay OFF before enabling OUTPUT to avoid any boot glitch.
    digitalWrite(_relay_pin, LOW);
    pinMode(_relay_pin, OUTPUT);

    // GPIO5 is driven by the Shelly SW input circuit (external pull-up/rectifier).
    pinMode(_switch_pin, INPUT);

    s_instance = this;
    _setup_time = millis();
}

void IRAM_ATTR GENERIC_TOOGLE::handle_switch_isr()
{
    if (s_instance != nullptr)
    {
        s_instance->on_switch_edge_isr();
    }
}

void GENERIC_TOOGLE::handle_switch_ticker()
{
    if (s_instance != nullptr)
    {
        s_instance->on_switch_ticker();
    }
}

// Faithful port of shelly_salorn.js burst detection:
// The Shelly SW input picks up single-spike mains EMI when other lights switch.
// A real wall-switch activation produces a burst of edges spaced <20 ms apart
// (e.g. ~10 ms 50 Hz half-cycles / contact bounce). After MAX_BOUNCES+1 rapid
// intervals (3 edges), toggle once and ignore further edges for 255 ms.
void IRAM_ATTR GENERIC_TOOGLE::on_switch_edge_isr()
{
    const uint32_t now_ms = millis();
    const uint32_t now_us = micros();

    if (_in_lockout)
    {
        if (static_cast<uint32_t>(now_ms - _lockout_start_ms) < LOCKOUT_MS)
        {
            return;
        }
        _in_lockout = false;
        _bounce_count = 0;
        _has_prev_edge = false;
    }

    if (_has_prev_edge && static_cast<uint32_t>(now_us - _last_edge_us) < MIN_EDGE_GAP_US)
    {
        return;
    }

    const uint32_t dt_ms = _has_prev_edge
                               ? static_cast<uint32_t>(now_ms - _last_edge_ms)
                               : BURST_WINDOW_MS;
    _last_edge_ms = now_ms;
    _last_edge_us = now_us;
    _has_prev_edge = true;

    if (dt_ms < BURST_WINDOW_MS)
    {
        if (++_bounce_count > MAX_BOUNCES)
        {
            _in_lockout = true;
            _lockout_start_ms = now_ms;
            _bounce_count = 0;
            _has_prev_edge = false;
            _toggle_pending = true;
        }
    }
    else
    {
        _bounce_count = 0;
    }
}

void GENERIC_TOOGLE::apply_relay_state(const bool new_state, const bool from_manual)
{
    noInterrupts();
    const bool changed = (new_state != state);
    if (changed)
    {
        // Suppress self-induced relay switching EMI on GPIO5.
        _in_lockout = true;
        _lockout_start_ms = millis();
        _bounce_count = 0;
        _has_prev_edge = false;
        _toggle_pending = false;
    }
    state = new_state;
    digitalWrite(_relay_pin, state ? HIGH : LOW);
    if (from_manual)
    {
        _manual_sync_pending = true;
        _manual_reported_state = state;
    }
    else
    {
        _manual_sync_pending = false;
    }
    interrupts();
}

// Polled every 10 ms by Ticker so wall-switch presses toggle the physical relay
// immediately even while EspMQTTClient blocks on DNS/TCP/MQTT reconnects.
void GENERIC_TOOGLE::on_switch_ticker()
{
    bool should_toggle = false;
    bool next_state = false;
    noInterrupts();
    if (_toggle_pending)
    {
        _toggle_pending = false;
        should_toggle = true;
        next_state = !state;
    }
    interrupts();

    if (should_toggle)
    {
        apply_relay_state(next_state, true);
    }
}

void GENERIC_TOOGLE::set_state(const bool new_state)
{
    apply_relay_state(new_state, false);
    report_state();
}

void GENERIC_TOOGLE::loop()
{
    if (!_interrupt_attached)
    {
        if (millis() - _setup_time >= START_DELAY_MS)
        {
            attachInterrupt(digitalPinToInterrupt(_switch_pin), handle_switch_isr, CHANGE);
            _switch_ticker.attach_ms(SWITCH_TICKER_MS, handle_switch_ticker);
            _interrupt_attached = true;
        }
        return;
    }

    bool sync_manual = false;
    bool reported_state = false;
    noInterrupts();
    if (_manual_sync_pending)
    {
        _manual_sync_pending = false;
        sync_manual = true;
        reported_state = _manual_reported_state;
    }
    interrupts();

    if (sync_manual)
    {
        report_state();
        report_manual(reported_state ? "true" : "false");
    }
}
