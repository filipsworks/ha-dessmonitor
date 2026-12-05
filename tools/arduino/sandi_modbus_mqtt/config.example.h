// Copy to config.h (ignored by git) and fill in.
#pragma once

#define WIFI_SSID "my-wifi"
#define WIFI_PASS "my-wifi-password"

#define MQTT_HOST "192.168.1.10"  // Home Assistant / Mosquitto broker
#define MQTT_PORT 1883
#define MQTT_USER "mqtt-user"  // nullptr when the broker has no login
#define MQTT_PASS "mqtt-password"

#define DEVICE_ID "sandi"          // MQTT topic prefix and entity id prefix (no spaces)
#define DEVICE_NAME "Sandi Solar"  // device name in Home Assistant

// UART to the TTL side of the RS232 (MAX3232) or RS485 module.
#define INV_RX_PIN 16  // ESP32 RX <- module TXD / RO
#define INV_TX_PIN 17  // ESP32 TX -> module RXD / DI
// RS485 module with DE/RE pins: tie DE and RE together to this GPIO.
// RS232 (MAX3232) or an RS485 module with automatic direction: -1.
#define RS485_DE_PIN -1

#define INV_BAUD 9600
#define INV_SLAVE 1

#define POLL_MS 5000            // telemetry
#define SETTINGS_POLL_MS 60000  // settings (also re-read after every write)
