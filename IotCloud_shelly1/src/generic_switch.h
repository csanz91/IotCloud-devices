#pragma once

#include <Arduino.h>
#include <Ticker.h>
#include <sensors/switch.h>

class GENERIC_TOOGLE : public SwitchSensor
{
private:
    static GENERIC_TOOGLE *s_instance;
    static void IRAM_ATTR handle_switch_isr();
    static void handle_switch_ticker();

    const uint8_t _relay_pin;
    const uint8_t _switch_pin;
    Ticker _switch_ticker;

    bool _interrupt_attached = false;
    unsigned long _setup_time = 0;

    volatile bool _toggle_pending = false;
    volatile bool _manual_sync_pending = false;
    volatile bool _manual_reported_state = false;
    volatile bool _in_lockout = false;
    volatile uint32_t _lockout_start_ms = 0;
    volatile uint32_t _last_edge_ms = 0;
    volatile uint32_t _last_edge_us = 0;
    volatile uint8_t _bounce_count = 0;
    volatile bool _has_prev_edge = false;

    static constexpr unsigned long START_DELAY_MS = 2000;
    static constexpr uint32_t SWITCH_TICKER_MS = 10;
    static constexpr uint32_t BURST_WINDOW_MS = 20;
    static constexpr uint32_t LOCKOUT_MS = 255;
    static constexpr uint32_t MIN_EDGE_GAP_US = 50;
    static constexpr uint8_t MAX_BOUNCES = 1;

    void IRAM_ATTR on_switch_edge_isr();
    void on_switch_ticker();
    void apply_relay_state(bool new_state, bool from_manual);
    void set_state(bool) override;
    void loop() override;

public:
    GENERIC_TOOGLE(
        const char *sensor_id,
        const char *sensor_name,
        uint8_t relay_pin,
        uint8_t switch_pin,
        const char *sensor_type = "light",
        const char *sensor_sub_type = "light_switch");
};
