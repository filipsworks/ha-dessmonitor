// Local Modbus RTU bridge for Sandi/Anenji inverters (DessMonitor devcode 6544 family).
//
// ESP32 <-> RS232 (MAX3232) or RS485 TTL module <-> inverter RJ45 port.
// Publishes telemetry and settings to MQTT with Home Assistant discovery and
// accepts writes for the settings listed in sandi_map.h. See README.md.
//
// Board: any ESP32 (Arduino core 2.x or 3.x). Library: PubSubClient.

#include <PubSubClient.h>
#include <WiFi.h>

#include "config.h"
#include "modbus_rtu.h"
#include "sandi_map.h"

using namespace sandi;

#define TOPIC_STATE DEVICE_ID "/state"
#define TOPIC_STATUS DEVICE_ID "/status"
#define TOPIC_SET DEVICE_ID "/set/"

constexpr uint32_t kResponseTimeoutMs = 500;
constexpr uint32_t kFrameGapMs = 60;  // quiet time between requests
constexpr uint8_t kOfflineAfterFailedPolls = 3;

HardwareSerial& inv = Serial1;
WiFiClient net;
PubSubClient mqtt(net);

constexpr uint16_t kCacheBase = 100;
uint16_t cache[705 - kCacheBase];  // raw registers 100..704
bool blockOk[kBlockCount];         // block was read at least once
bool announced[kBlockCount + 1];   // last slot: buttons
uint16_t protocol = 0;             // register 184; 3..6 means this map applies
char serialNo[2 * kSerialRegs + 1] = "";
uint8_t failedPolls = 0;
bool online = false;

struct Pending {
  const Reg* reg;
  uint16_t raw;
};
Pending pending[8];
uint8_t pendingCount = 0;

// ---------------------------------------------------------------- Modbus ---

size_t transact(const uint8_t* req, size_t reqLen, uint8_t* resp, size_t expected) {
  static uint32_t lastEnd = 0;
  while (millis() - lastEnd < kFrameGapMs) delay(1);
  while (inv.available()) inv.read();

  if (RS485_DE_PIN >= 0) digitalWrite(RS485_DE_PIN, HIGH);
  inv.write(req, reqLen);
  inv.flush();  // waits until the last bit has left the UART
  if (RS485_DE_PIN >= 0) digitalWrite(RS485_DE_PIN, LOW);

  size_t len = 0;
  uint32_t start = millis();
  while (millis() - start < kResponseTimeoutMs && !mb::complete(resp, len, req[1], expected)) {
    while (inv.available() && len < expected) resp[len++] = inv.read();
    delay(1);
  }
  lastEnd = millis();
  return len;
}

bool readRegs(uint16_t start, uint16_t count, uint16_t* out) {
  uint8_t req[8];
  uint8_t resp[5 + 2 * mb::kMaxRegs];
  size_t len = transact(req, mb::buildRead(req, INV_SLAVE, start, count), resp,
                        mb::readResponseLength(count));
  if (mb::parseRead(resp, len, INV_SLAVE, count, out)) return true;
  Serial.printf("read %u+%u failed (%u bytes)\n", start, count, (unsigned)len);
  return false;
}

bool writeReg(uint16_t addr, uint16_t value) {
  uint8_t req[11];
  uint8_t resp[mb::kWriteResponseLength];
  size_t len = transact(req, mb::buildWrite(req, INV_SLAVE, addr, &value, 1), resp,
                        mb::kWriteResponseLength);
  if (mb::parseWrite(resp, len, INV_SLAVE, addr, 1)) return true;
  if (len == mb::kExceptionLength && mb::crcOk(resp, len)) {
    // 01: read-only, 03: out of range, 07: not allowed in this working mode
    Serial.printf("write %u=%u rejected, exception %u\n", addr, value, resp[2]);
  } else {
    Serial.printf("write %u=%u failed (%u bytes)\n", addr, value, (unsigned)len);
  }
  return false;
}

bool readBlock(size_t i) {
  const Block& b = kBlocks[i];
  if (!readRegs(b.start, b.count, &cache[b.start - kCacheBase])) return false;
  blockOk[i] = true;
  return true;
}

bool identify() {
  uint16_t value;
  if (!readRegs(kProtocolAddr, 1, &value)) return false;
  protocol = value;
  if (protocol < 3 || protocol > 6) {
    // Fail closed: another register map would decode and write the wrong values.
    Serial.printf("register 184 = %u: not the 2024 Sandi/Anenji map, staying passive\n", protocol);
    return false;
  }
  uint16_t sn[kSerialRegs];
  if (readRegs(kSerialAddr, kSerialRegs, sn)) {
    size_t n = 0;
    for (uint16_t w : sn) {
      for (uint8_t c : {uint8_t(w >> 8), uint8_t(w & 0xFF)}) {
        if (c > 0x20 && c < 0x7F && c != '"' && c != '\\') serialNo[n++] = c;
      }
    }
    serialNo[n] = '\0';
  }
  Serial.printf("inverter protocol %u, serial %s\n", protocol, serialNo);
  return true;
}

// ---------------------------------------------------------------- Values ---

int32_t rawValue(const Reg& r) {
  const uint16_t* p = &cache[r.addr - kCacheBase];
  if (r.fmt == kS16) return (int16_t)p[0];
  if (r.fmt == kU32) return (int32_t)(((uint32_t)p[0] << 16) | p[1]);
  return p[0];
}

bool ready(const Reg& r) {
  int b = blockOf(r);
  return b >= 0 && blockOk[b];
}

// JSON value for the state topic.
void formatValue(const Reg& r, char* out, size_t len) {
  int32_t raw = rawValue(r);
  char text[24];
  if (r.options && label(r.options, raw, text, sizeof text)) {
    snprintf(out, len, "\"%s\"", text);
  } else if (r.options) {
    snprintf(out, len, "\"%ld\"", (long)raw);
  } else if (r.fmt == kU32) {
    snprintf(out, len, "%.*f", decimals(r.scale), (uint32_t)raw * (double)r.scale);
  } else {
    snprintf(out, len, "%.*f", decimals(r.scale), raw * (double)r.scale);
  }
}

void publishState() {
  static char buf[3072];
  size_t n = 1;
  buf[0] = '{';
  for (const Reg& r : kRegs) {
    if (r.kind == kButton || !ready(r)) continue;
    char value[32];
    formatValue(r, value, sizeof value);
    n += snprintf(buf + n, sizeof buf - n, "%s\"%s\":%s", n > 1 ? "," : "", r.key, value);
    if (n >= sizeof buf - 2) return;  // never publish truncated JSON
  }
  buf[n++] = '}';
  buf[n] = '\0';
  mqtt.publish(TOPIC_STATE, buf);
}

void setOnline(bool value) {
  if (value == online) return;
  online = value;
  mqtt.publish(TOPIC_STATUS, online ? "online" : "offline", true);
}

// ------------------------------------------------------------- Discovery ---

void announce(const Reg& r) {
  static const char* components[] = {"sensor", "number", "select", "button"};
  char topic[128];
  snprintf(topic, sizeof topic, "homeassistant/%s/%s/%s/config", components[r.kind], DEVICE_ID,
           r.key);

  static char p[1024];
  int n = snprintf(p, sizeof p,
                   "{\"name\":\"%s\",\"uniq_id\":\"%s_%s\",\"avty_t\":\"" TOPIC_STATUS "\","
                   "\"dev\":{\"ids\":[\"%s\"],\"name\":\"%s\",\"mf\":\"Sandi Solar\","
                   "\"mdl\":\"Modbus protocol %u\",\"sn\":\"%s\"}",
                   r.name, DEVICE_ID, r.key, DEVICE_ID, DEVICE_NAME, protocol, serialNo);
  if (r.kind != kButton) {
    n += snprintf(p + n, sizeof p - n,
                  ",\"stat_t\":\"" TOPIC_STATE "\",\"val_tpl\":\"{{ value_json.%s }}\"", r.key);
  }
  if (r.kind != kSensor) {
    n += snprintf(p + n, sizeof p - n, ",\"cmd_t\":\"" TOPIC_SET "%s\"", r.key);
  }
  if (r.unit) n += snprintf(p + n, sizeof p - n, ",\"unit_of_meas\":\"%s\"", r.unit);
  if (r.dclass) n += snprintf(p + n, sizeof p - n, ",\"dev_cla\":\"%s\"", r.dclass);
  if (r.kind == kSensor && r.unit) {
    bool energy = r.dclass && strcmp(r.dclass, "energy") == 0;
    n += snprintf(p + n, sizeof p - n, ",\"stat_cla\":\"%s\"",
                  energy ? "total_increasing" : "measurement");
  }
  if (r.kind == kNumber) {
    n += snprintf(p + n, sizeof p - n, ",\"min\":%g,\"max\":%g,\"step\":%g,\"mode\":\"box\"",
                  r.min, r.max, r.step);
  }
  if (r.kind == kSelect) {
    n += snprintf(p + n, sizeof p - n, ",\"ops\":[");
    bool first = true;
    for (int v = (int)r.min; v <= (int)r.max; v++) {
      char text[24];
      if (!label(r.options, v, text, sizeof text)) continue;
      n += snprintf(p + n, sizeof p - n, "%s\"%s\"", first ? "" : ",", text);
      first = false;
    }
    n += snprintf(p + n, sizeof p - n, "]");
  }
  if (r.kind == kButton) n += snprintf(p + n, sizeof p - n, ",\"pl_prs\":\"PRESS\"");
  n += snprintf(p + n, sizeof p - n, "}");
  if (n >= (int)sizeof p) {
    Serial.printf("discovery for %s too long\n", r.key);
    return;
  }
  mqtt.publish(topic, p, true);
}

void announceReady() {
  if (!mqtt.connected()) return;
  for (size_t i = 0; i <= kBlockCount; i++) {
    bool isButtons = i == kBlockCount;
    if (announced[i] || (!isButtons && !blockOk[i])) continue;
    for (const Reg& r : kRegs) {
      if (isButtons ? r.kind == kButton : blockOf(r) == (int)i) announce(r);
    }
    announced[i] = true;
  }
}

// ---------------------------------------------------------------- Writes ---

void onMessage(char* topic, byte* payload, unsigned int length) {
  const Reg* r = find(topic + strlen(TOPIC_SET));
  char text[16];
  uint16_t raw;
  if (!r || r->kind == kSensor || length >= sizeof text) return;
  memcpy(text, payload, length);
  text[length] = '\0';
  if (!encode(*r, text, &raw)) {
    Serial.printf("rejected %s=%s\n", r->key, text);
    return;
  }
  if (pendingCount < sizeof pending / sizeof pending[0]) pending[pendingCount++] = {r, raw};
}

void processWrites() {
  for (uint8_t i = 0; i < pendingCount; i++) {
    const Reg& r = *pending[i].reg;
    uint16_t raw = pending[i].raw;
    int b = blockOf(r);
    if (r.kind != kButton && !ready(r)) continue;  // never write blind
    // Skip no-op writes: they would only wear the inverter's EEPROM.
    if (r.kind == kButton || cache[r.addr - kCacheBase] != raw) {
      Serial.printf("write %s=%u\n", r.key, raw);
      if (!writeReg(r.addr, raw)) continue;
    }
    if (b >= 0) readBlock(b);
  }
  if (pendingCount) publishState();
  pendingCount = 0;
}

// ----------------------------------------------------------- Connections ---

void maintainMqtt() {
  static uint32_t lastAttempt = 0;
  if (mqtt.connected() || WiFi.status() != WL_CONNECTED) return;
  if (lastAttempt && millis() - lastAttempt < 5000) return;
  lastAttempt = millis();
  if (!mqtt.connect(DEVICE_ID, MQTT_USER, MQTT_PASS, TOPIC_STATUS, 0, true, "offline")) {
    Serial.printf("MQTT connect failed, state %d\n", mqtt.state());
    return;
  }
  Serial.println("MQTT connected");
  mqtt.subscribe(TOPIC_SET "+");
  memset(announced, 0, sizeof announced);
  mqtt.publish(TOPIC_STATUS, online ? "online" : "offline", true);
}

void setup() {
  Serial.begin(115200);
  if (RS485_DE_PIN >= 0) {
    pinMode(RS485_DE_PIN, OUTPUT);
    digitalWrite(RS485_DE_PIN, LOW);
  }
  inv.begin(INV_BAUD, SERIAL_8N1, INV_RX_PIN, INV_TX_PIN);

  WiFi.setHostname(DEVICE_ID);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setBufferSize(4096);
  mqtt.setCallback(onMessage);
}

void loop() {
  static uint32_t lastPoll = 0, lastSettings = 0, lastIdentify = 0;
  static bool identified = false;

  maintainMqtt();
  mqtt.loop();

  uint32_t now = millis();
  if (!identified) {
    if (lastIdentify && now - lastIdentify < 30000) return;
    lastIdentify = now;
    identified = identify();
    return;
  }

  processWrites();
  if (now - lastPoll < POLL_MS) return;
  lastPoll = now;

  bool anyOk = false;
  bool settings = !lastSettings || now - lastSettings >= SETTINGS_POLL_MS;
  if (settings) lastSettings = now;
  for (size_t i = 0; i < kBlockCount; i++) {
    if (kBlocks[i].settings && !settings) continue;
    anyOk |= readBlock(i);
    mqtt.loop();
  }

  if (anyOk) {
    failedPolls = 0;
  } else if (failedPolls < 255) {
    failedPolls++;
  }
  if (!mqtt.connected()) return;
  if (anyOk) {
    announceReady();
    publishState();
  }
  setOnline(failedPolls < kOfflineAfterFailedPolls);
}
