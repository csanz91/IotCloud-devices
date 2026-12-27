#if defined(ARDUINO) && defined(ESP32)

#include "ble_scanner_sensor.h"

#include <esp32-hal-bt.h>
#include <esp_bt.h>
// Tells the core this firmware uses BLE, so it doesn't free the BLE memory at boot.
#include <esp32-hal-alloc-ble-mem.h>
#ifdef BLE_ENABLE_WAKE
#include <esp_mac.h>
#include <esp_ota_ops.h>
#include <nvs.h>
#endif

#include "ble_hci.h"

namespace
{
constexpr char SIGHTING_ENDPOINT[] = "aux/ble/sighting";
#ifdef BLE_ENABLE_WAKE
constexpr char WAKE_REMOTE_MAC_ENDPOINT[] = "aux/wakeRemoteMac";
constexpr char WAKE_TV_ENDPOINT[] = "aux/wakeTv";
constexpr char WAKE_NVS_NAMESPACE[] = "ble_wake";
constexpr char WAKE_NVS_REMOTE_KEY[] = "remote_mac";
constexpr uint8_t HCI_ERR_COMMAND_DISALLOWED = 0x0C;
#endif
constexpr uint32_t COMMAND_DONE_FLAG = 1u << 24;

// VHCI has a single host; this is the sensor that owns it.
BleScannerSensor *vhci_owner = nullptr;

void on_send_available() {}

int on_packet(uint8_t *data, uint16_t len)
{
    if (vhci_owner != nullptr)
        vhci_owner->on_controller_packet(data, len);
    return 0;
}

esp_vhci_host_callback_t vhci_callbacks = {on_send_available, on_packet};

void beacon_sink(void *ctx, const uint8_t token[BLE_TOKEN_LEN], int8_t rssi)
{
    static_cast<BleScannerSensor *>(ctx)->enqueue_sample(token, rssi);
}
} // namespace

BleScannerSensor::BleScannerSensor(const char *sensor_id, const char *sensor_name)
    : BaseSensor(sensor_id, sensor_name, "ble_scanner", "{}")
{
}

void BleScannerSensor::init(char *mqtt_header, EspMQTTClient *mqtt_client)
{
    BaseSensor::init(mqtt_header, mqtt_client);
#ifdef BLE_ENABLE_WAKE
    if (_mqtt_client == nullptr)
        return;

    char topic[128];
    construct_topic(topic, sizeof(topic), WAKE_REMOTE_MAC_ENDPOINT);
    _mqtt_client->subscribe(topic, [this](const String &payload)
                            { on_wake_remote_mac(payload); });

    construct_topic(topic, sizeof(topic), WAKE_TV_ENDPOINT);
    _mqtt_client->subscribe(topic, [this](const String &payload)
                            { on_wake_tv(payload); });
#endif
}

void BleScannerSensor::begin_scanning()
{
    if (_state != State::Off || vhci_owner != nullptr)
        return;

    _queue = xQueueCreate(QUEUE_LENGTH, sizeof(Sample));
    if (_queue == nullptr)
    {
        IOTCLOUD_LOG_PRINTLN(F("BLE: queue allocation failed"));
        return;
    }

#ifdef BLE_ENABLE_WAKE
    load_wake_remote_mac();
    if (_has_wake_remote_mac)
    {
        const esp_err_t err = esp_iface_mac_addr_set(_wake_remote_mac, ESP_MAC_BT);
        if (err != ESP_OK)
        {
            IOTCLOUD_LOG_PRINT(F("BLE: failed to set BT MAC, err="));
            IOTCLOUD_LOG_PRINTLN(static_cast<int>(err));
        }
        else
        {
            IOTCLOUD_LOG_PRINTLN(F("BLE: using configured wake remote BT MAC"));
        }
    }
#endif

    if (!btStartMode(BT_MODE_BLE))
    {
        IOTCLOUD_LOG_PRINTLN(F("BLE: controller start failed"));
        return;
    }

    vhci_owner = this;
    if (esp_vhci_host_register_callback(&vhci_callbacks) != ESP_OK)
    {
        IOTCLOUD_LOG_PRINTLN(F("BLE: VHCI register failed"));
        vhci_owner = nullptr;
        return;
    }

    const uint32_t now = millis();
    _last_stats_log_ms = now;
    _state = State::Starting;
    _step = 0;
    _step_sent = false;
}

void BleScannerSensor::on_controller_packet(const uint8_t *data, uint16_t len)
{
    BleHciEventInfo info;
    ble_hci_parse_event(data, len, info, beacon_sink, this);
    if (info.adv_reports > 0)
        _last_adv_ms.store(millis());
    if (info.command_done)
        _command_result.store(COMMAND_DONE_FLAG | (uint32_t(info.opcode) << 8) | info.status);
#ifdef BLE_ENABLE_WAKE
    if (info.conn_complete)
        _wake_conn_handle.store(info.conn_handle);
    if (info.disconnect_complete && _wake_conn_handle.load() == info.conn_handle)
        _wake_conn_handle.store(BLE_HCI_CONN_HANDLE_NONE);
#endif
}

void BleScannerSensor::enqueue_sample(const uint8_t token[BLE_TOKEN_LEN], int8_t rssi)
{
    Sample sample;
    memcpy(sample.token, token, BLE_TOKEN_LEN);
    sample.rssi = rssi;
    if (xQueueSend(_queue, &sample, 0) != pdTRUE)
        _queue_drops.fetch_add(1);
}

bool BleScannerSensor::send_step()
{
    uint8_t cmd[BLE_HCI_MAX_COMMAND_LEN];
    size_t len = 0;
    switch (_step)
    {
    case 0:
        len = ble_hci_cmd_reset(cmd);
        break;
    case 1:
        len = ble_hci_cmd_set_event_mask(cmd);
        break;
    case 2:
        len = ble_hci_cmd_le_set_scan_params(cmd, BLE_SCAN_INTERVAL_MS, BLE_SCAN_WINDOW_MS);
        break;
    default:
        len = ble_hci_cmd_le_set_scan_enable(cmd, true);
        break;
    }
    if (!esp_vhci_host_check_send_available())
        return false;
    _command_result.store(0);
    esp_vhci_host_send_packet(cmd, len);
    return true;
}

void BleScannerSensor::run_init(uint32_t now_ms)
{
    if (!_step_sent)
    {
        if (send_step())
        {
            _step_sent = true;
            _step_sent_ms = now_ms;
        }
        return;
    }

    static constexpr uint16_t STEP_OPCODES[INIT_STEPS] = {
        BLE_HCI_OP_RESET, BLE_HCI_OP_SET_EVENT_MASK,
        BLE_HCI_OP_LE_SET_SCAN_PARAMS, BLE_HCI_OP_LE_SET_SCAN_ENABLE};

    const uint32_t result = _command_result.load();
    const uint16_t opcode = (result >> 8) & 0xFFFF;
    if ((result & COMMAND_DONE_FLAG) == 0 || opcode != STEP_OPCODES[_step])
    {
        if (now_ms - _step_sent_ms >= COMMAND_TIMEOUT_MS)
            restart_init(now_ms, F("command timeout"));
        return;
    }

    const uint8_t status = result & 0xFF;
    if (status != 0)
    {
        IOTCLOUD_LOG_PRINT(F("BLE: HCI step "));
        IOTCLOUD_LOG_PRINT(_step);
        IOTCLOUD_LOG_PRINT(F(" status 0x"));
        IOTCLOUD_LOG_PRINTLN(String(status, HEX));
        restart_init(now_ms, F("command failed"));
        return;
    }

    _step++;
    _step_sent = false;
    if (_step >= INIT_STEPS)
    {
        _state = State::Scanning;
        _scanning_since_ms = now_ms;
        _last_adv_ms.store(now_ms);
        IOTCLOUD_LOG_PRINTLN(F("BLE: scanning"));
    }
}

void BleScannerSensor::restart_init(uint32_t now_ms, const __FlashStringHelper *reason)
{
    IOTCLOUD_LOG_PRINT(F("BLE: restarting scan, "));
    IOTCLOUD_LOG_PRINTLN(reason);
#ifdef BLE_ENABLE_WAKE
    _wake_state = WakeState::Idle;
    _wake_step_sent = false;
    _wake_conn_handle.store(BLE_HCI_CONN_HANDLE_NONE);
#endif
    _state = State::Backoff;
    _backoff_since_ms = now_ms;
}

void BleScannerSensor::loop()
{
    if (_state == State::Off)
        return;

    const uint32_t now = millis();
    track_mqtt(now);

#ifdef BLE_ENABLE_WAKE
    maybe_reboot(now);
#endif

    switch (_state)
    {
    case State::Starting:
        run_init(now);
        break;
    case State::Backoff:
        if (now - _backoff_since_ms >= RETRY_DELAY_MS)
        {
            _state = State::Starting;
            _step = 0;
            _step_sent = false;
        }
        break;
    case State::Scanning:
#ifdef BLE_ENABLE_WAKE
        run_wake(now);
#endif
        if (now - _last_adv_ms.load() >= SILENCE_RESTART_MS)
            restart_init(now, F("no advertising heard"));
        break;
    default:
        break;
    }

    Sample sample;
    while (xQueueReceive(_queue, &sample, 0) == pdTRUE)
    {
        if (!_tracker.add_sample(sample.token, sample.rssi, now))
            _table_drops++;
    }

    BleSightingReport report;
    while (_tracker.poll(now, report))
        publish(report);

    log_stats(now);
}

void BleScannerSensor::track_mqtt(uint32_t now_ms)
{
    const bool connected = _mqtt_client != nullptr && _mqtt_client->isConnected();
    if (connected && !_mqtt_was_connected)
        _mqtt_connected_since_ms = now_ms;
    _mqtt_was_connected = connected;
}

bool BleScannerSensor::healthy_for(uint32_t min_ms) const
{
    if (_state != State::Scanning || !_mqtt_was_connected)
        return false;
    const uint32_t now = millis();
    return now - _scanning_since_ms >= min_ms && now - _mqtt_connected_since_ms >= min_ms;
}

void BleScannerSensor::publish(const BleSightingReport &report)
{
    // Sightings are only useful live: drop them while offline (QoS 0, not retained).
    if (_mqtt_client == nullptr || !_mqtt_client->isConnected())
        return;

    char payload[64];
    int len;
    if (report.gone)
    {
        len = snprintf(payload, sizeof(payload), "{\"t\":\"%s\",\"gone\":true}", report.token_hex);
    }
    else
    {
        len = snprintf(payload, sizeof(payload), "{\"t\":\"%s\",\"rssi\":%d,\"n\":%u}",
                       report.token_hex, report.rssi, static_cast<unsigned>(report.samples));
    }
    if (len <= 0 || static_cast<size_t>(len) >= sizeof(payload))
        return;

    char topic[128];
    construct_topic(topic, sizeof(topic), SIGHTING_ENDPOINT);
    _mqtt_client->publish(topic, reinterpret_cast<const uint8_t *>(payload), len, false);
}

void BleScannerSensor::log_stats(uint32_t now_ms)
{
    if (now_ms - _last_stats_log_ms < STATS_LOG_INTERVAL_MS)
        return;
    _last_stats_log_ms = now_ms;

    IOTCLOUD_LOG_PRINT(F("BLE: tokens="));
    IOTCLOUD_LOG_PRINT(_tracker.size());
    IOTCLOUD_LOG_PRINT(F(" drops queue="));
    IOTCLOUD_LOG_PRINT(_queue_drops.exchange(0));
    IOTCLOUD_LOG_PRINT(F(" table="));
    IOTCLOUD_LOG_PRINT(_table_drops);
    IOTCLOUD_LOG_PRINT(F(" min_free_heap="));
    IOTCLOUD_LOG_PRINTLN(ESP.getMinFreeHeap());
    _table_drops = 0;
}

#ifdef BLE_ENABLE_WAKE
void BleScannerSensor::load_wake_remote_mac()
{
    _has_wake_remote_mac = false;
    nvs_handle_t handle;
    if (nvs_open(WAKE_NVS_NAMESPACE, NVS_READONLY, &handle) != ESP_OK)
        return;
    size_t len = sizeof(_wake_remote_mac);
    const esp_err_t err = nvs_get_blob(handle, WAKE_NVS_REMOTE_KEY, _wake_remote_mac, &len);
    nvs_close(handle);
    if (err == ESP_OK && len == sizeof(_wake_remote_mac))
    {
        for (uint8_t b : _wake_remote_mac)
        {
            if (b != 0)
            {
                _has_wake_remote_mac = true;
                break;
            }
        }
    }
}

void BleScannerSensor::on_wake_remote_mac(const String &payload)
{
    String trimmed = payload;
    trimmed.trim();

    uint8_t next_mac[6] = {};
    bool next_has = false;
    if (trimmed.length() > 0)
    {
        if (!ble_parse_mac(trimmed.c_str(), next_mac))
        {
            IOTCLOUD_LOG_PRINTLN(F("BLE wake: invalid remote MAC"));
            return;
        }
        next_has = true;
    }

    if (next_has == _has_wake_remote_mac &&
        (!next_has || memcmp(next_mac, _wake_remote_mac, sizeof(next_mac)) == 0))
    {
        return;
    }

    nvs_handle_t handle;
    if (nvs_open(WAKE_NVS_NAMESPACE, NVS_READWRITE, &handle) != ESP_OK)
    {
        IOTCLOUD_LOG_PRINTLN(F("BLE wake: NVS open failed"));
        return;
    }
    const esp_err_t err = next_has
                              ? nvs_set_blob(handle, WAKE_NVS_REMOTE_KEY, next_mac, sizeof(next_mac))
                              : nvs_erase_key(handle, WAKE_NVS_REMOTE_KEY);
    if (err == ESP_OK || err == ESP_ERR_NVS_NOT_FOUND)
        nvs_commit(handle);
    nvs_close(handle);

    if (err != ESP_OK && err != ESP_ERR_NVS_NOT_FOUND)
    {
        IOTCLOUD_LOG_PRINTLN(F("BLE wake: NVS save failed"));
        return;
    }

    memcpy(_wake_remote_mac, next_mac, sizeof(_wake_remote_mac));
    _has_wake_remote_mac = next_has;
    _pending_reboot = true;
    _reboot_after_ms = millis() + REBOOT_DELAY_MS;
    IOTCLOUD_LOG_PRINTLN(F("BLE wake: remote MAC updated, rebooting once OTA verified"));
}

void BleScannerSensor::on_wake_tv(const String &payload)
{
    String trimmed = payload;
    trimmed.trim();
    if (trimmed.length() == 0)
        return;

    bool connectable = true;
    const int comma = trimmed.indexOf(',');
    if (comma >= 0)
    {
        String mode = trimmed.substring(comma + 1);
        mode.trim();
        if (mode.equalsIgnoreCase("nonconn"))
            connectable = false;
        trimmed = trimmed.substring(0, comma);
        trimmed.trim();
    }

    uint8_t tv_mac[6];
    if (!ble_parse_mac(trimmed.c_str(), tv_mac))
    {
        IOTCLOUD_LOG_PRINTLN(F("BLE wake: invalid TV MAC"));
        return;
    }
    if (!_has_wake_remote_mac)
    {
        IOTCLOUD_LOG_PRINTLN(F("BLE wake: ignored, wakeRemoteMac not configured"));
        return;
    }
    if (_state != State::Scanning)
    {
        IOTCLOUD_LOG_PRINTLN(F("BLE wake: ignored, scanner not ready"));
        return;
    }
    if (_wake_state != WakeState::Idle)
    {
        IOTCLOUD_LOG_PRINTLN(F("BLE wake: ignored, wake already in progress"));
        return;
    }

    memcpy(_wake_tv_mac, tv_mac, sizeof(_wake_tv_mac));
    _wake_connectable = connectable;
    _wake_state = WakeState::SetParams;
    _wake_step_sent = false;
    IOTCLOUD_LOG_PRINTLN(F("BLE wake: starting Xiaomi TV advertisement"));
}

bool BleScannerSensor::send_wake_step()
{
    uint8_t cmd[BLE_HCI_MAX_COMMAND_LEN];
    size_t len = 0;
    switch (_wake_state)
    {
    case WakeState::SetParams:
        len = ble_hci_cmd_le_set_adv_params(cmd, _wake_connectable);
        break;
    case WakeState::SetData:
        len = ble_hci_cmd_le_set_xiaomi_wake_adv_data(cmd, _wake_tv_mac);
        break;
    case WakeState::StartAdv:
        len = ble_hci_cmd_le_set_adv_enable(cmd, true);
        break;
    case WakeState::StopAdv:
        len = ble_hci_cmd_le_set_adv_enable(cmd, false);
        break;
    case WakeState::Disconnect:
        len = ble_hci_cmd_disconnect(cmd, _wake_conn_handle.load());
        break;
    default:
        return false;
    }
    if (!esp_vhci_host_check_send_available())
        return false;
    _command_result.store(0);
    esp_vhci_host_send_packet(cmd, len);
    return true;
}

void BleScannerSensor::run_wake(uint32_t now_ms)
{
    if (_wake_state == WakeState::Idle)
        return;

    if (_wake_state == WakeState::Advertising)
    {
        if (now_ms - _wake_step_ms >= WAKE_ADV_DURATION_MS)
        {
            _wake_state = WakeState::StopAdv;
            _wake_step_sent = false;
        }
        return;
    }

    if (!_wake_step_sent)
    {
        if (send_wake_step())
        {
            _wake_step_sent = true;
            _wake_step_ms = now_ms;
        }
        return;
    }

    uint16_t expected_opcode = 0;
    switch (_wake_state)
    {
    case WakeState::SetParams:
        expected_opcode = BLE_HCI_OP_LE_SET_ADV_PARAMS;
        break;
    case WakeState::SetData:
        expected_opcode = BLE_HCI_OP_LE_SET_ADV_DATA;
        break;
    case WakeState::StartAdv:
        expected_opcode = BLE_HCI_OP_LE_SET_ADV_ENABLE;
        break;
    case WakeState::StopAdv:
        expected_opcode = BLE_HCI_OP_LE_SET_ADV_ENABLE;
        break;
    case WakeState::Disconnect:
        expected_opcode = BLE_HCI_OP_DISCONNECT;
        break;
    default:
        return;
    }

    const uint32_t result = _command_result.load();
    const uint16_t opcode = (result >> 8) & 0xFFFF;
    if ((result & COMMAND_DONE_FLAG) == 0 || opcode != expected_opcode)
    {
        if (now_ms - _wake_step_ms >= COMMAND_TIMEOUT_MS)
        {
            IOTCLOUD_LOG_PRINTLN(F("BLE wake: HCI command timeout"));
            _wake_state = WakeState::Idle;
            _wake_step_sent = false;
        }
        return;
    }

    const uint8_t status = result & 0xFF;
    const bool ok = (status == 0) ||
                    (_wake_state == WakeState::StopAdv && status == HCI_ERR_COMMAND_DISALLOWED);
    if (!ok)
    {
        IOTCLOUD_LOG_PRINT(F("BLE wake: HCI error 0x"));
        IOTCLOUD_LOG_PRINTLN(String(status, HEX));
        _wake_state = WakeState::Idle;
        _wake_step_sent = false;
        return;
    }

    _wake_step_sent = false;
    switch (_wake_state)
    {
    case WakeState::SetParams:
        _wake_state = WakeState::SetData;
        break;
    case WakeState::SetData:
        _wake_state = WakeState::StartAdv;
        break;
    case WakeState::StartAdv:
        _wake_state = WakeState::Advertising;
        _wake_step_ms = now_ms;
        break;
    case WakeState::StopAdv:
        if (_wake_conn_handle.load() != BLE_HCI_CONN_HANDLE_NONE)
        {
            _wake_state = WakeState::Disconnect;
        }
        else
        {
            _wake_state = WakeState::Idle;
            IOTCLOUD_LOG_PRINTLN(F("BLE wake: done"));
        }
        break;
    case WakeState::Disconnect:
        _wake_conn_handle.store(BLE_HCI_CONN_HANDLE_NONE);
        _wake_state = WakeState::Idle;
        IOTCLOUD_LOG_PRINTLN(F("BLE wake: disconnected and done"));
        break;
    default:
        _wake_state = WakeState::Idle;
        break;
    }
}

void BleScannerSensor::maybe_reboot(uint32_t now_ms)
{
    if (!_pending_reboot)
        return;
    if (static_cast<int32_t>(now_ms - _reboot_after_ms) < 0)
        return;
    esp_ota_img_states_t ota_state = ESP_OTA_IMG_UNDEFINED;
    const esp_partition_t *running = esp_ota_get_running_partition();
    if (running != nullptr &&
        esp_ota_get_state_partition(running, &ota_state) == ESP_OK &&
        ota_state == ESP_OTA_IMG_PENDING_VERIFY)
    {
        return;
    }
    IOTCLOUD_LOG_PRINTLN(F("BLE wake: restarting to apply BT MAC"));
    ESP.restart();
}
#endif

#endif // ARDUINO && ESP32
