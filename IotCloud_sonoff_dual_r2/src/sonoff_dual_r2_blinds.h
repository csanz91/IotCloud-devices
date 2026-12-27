#pragma once

#include <Arduino.h>
#include <sensors/toggle.h>

#include "blind_position.h"

class SonoffDualR2Blinds : public Toggle
{
public:
    SonoffDualR2Blinds(
        const char *sensor_id,
        const char *sensor_name,
        int relay_up_pin,
        int relay_down_pin,
        int status_led_pin);

    void init(char *mqtt_header, EspMQTTClient *mqtt_client) override;
    void loop() override;

protected:
    void set_toggle_state(ToggleState toggle_state) override;

private:
    enum Direction
    {
        STOPPED,
        OPENING,
        CLOSING
    };

    static constexpr unsigned long MIN_MOVEMENT_DURATION_MS = 250;
    // Both relays stay off at least this long before the motor reverses.
    static constexpr unsigned long REVERSAL_DEAD_TIME_MS = 500;
    // The MQTT client doesn't expose the retained flag. Retained messages
    // arrive right after subscribing, so syncs are ignored for this long after
    // each connection.
    static constexpr unsigned long SYNC_IGNORE_AFTER_CONNECT_MS = 5000;

    const int _relay_up_pin;
    const int _relay_down_pin;
    const int _status_led_pin;

    unsigned long _full_open_time = 16667;
    unsigned long _full_close_time = 18333;
    unsigned long _full_open_command_time = 23500;
    Direction _direction = STOPPED;
    unsigned long _movement_started_at = 0;
    unsigned long _movement_duration = 0;
    bool _status_led_enabled = true;

    // Reversal interlock: direction and time of the last stop, and a movement
    // waiting for the dead time to pass.
    Direction _last_direction = STOPPED;
    unsigned long _stopped_at = 0;
    Direction _pending_direction = STOPPED;
    unsigned long _pending_duration = 0;

    BlindPosition _position;
    // False once the motor has moved: the retained value is then out of date.
    bool _can_restore_position = true;
    unsigned long _connected_at = 0;

    void subscribe_command(EspMQTTClient *mqtt_client, const char *endpoint);
    void subscribe_timing(EspMQTTClient *mqtt_client, const char *endpoint, unsigned long *target);
    void subscribe_status_led_setting(EspMQTTClient *mqtt_client);
    void subscribe_position(EspMQTTClient *mqtt_client);
    void handle_command(const String &payload);
    void handle_sync_position(const String &payload);
    void restore_position(const String &payload);
    bool parse_movement(const String &payload, float *movement);
    unsigned long movement_duration(Direction direction, float percent) const;
    void start_movement(Direction direction, unsigned long duration);
    void energize(Direction direction, unsigned long duration);
    void stop_movement();
    void publish_movement();
    void publish_position();
    void apply_relays();
    void set_status_led(bool moving);
};
