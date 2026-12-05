// Minimal Modbus RTU master framing: function 0x03 (read) and 0x10 (write).
// No Arduino dependencies, so tools/arduino/sandi_modbus_mqtt/test can run it on a PC.
#pragma once

#include <stddef.h>
#include <stdint.h>

namespace mb {

constexpr uint16_t kMaxRegs = 125;

inline uint16_t crc16(const uint8_t* data, size_t len) {
  uint16_t crc = 0xFFFF;
  while (len--) {
    crc ^= *data++;
    for (int i = 0; i < 8; i++) crc = (crc & 1) ? (crc >> 1) ^ 0xA001 : crc >> 1;
  }
  return crc;
}

// Appends the CRC (low byte first, as on the wire) and returns the frame length.
inline size_t seal(uint8_t* frame, size_t len) {
  uint16_t crc = crc16(frame, len);
  frame[len] = crc & 0xFF;
  frame[len + 1] = crc >> 8;
  return len + 2;
}

inline bool crcOk(const uint8_t* frame, size_t len) {
  if (len < 4) return false;
  uint16_t crc = crc16(frame, len - 2);
  return frame[len - 2] == (crc & 0xFF) && frame[len - 1] == (crc >> 8);
}

// out needs 8 bytes.
inline size_t buildRead(uint8_t* out, uint8_t slave, uint16_t start, uint16_t count) {
  out[0] = slave;
  out[1] = 0x03;
  out[2] = start >> 8;
  out[3] = start & 0xFF;
  out[4] = count >> 8;
  out[5] = count & 0xFF;
  return seal(out, 6);
}

// out needs 9 + 2 * count bytes.
inline size_t buildWrite(uint8_t* out, uint8_t slave, uint16_t start, const uint16_t* values,
                         uint16_t count) {
  out[0] = slave;
  out[1] = 0x10;
  out[2] = start >> 8;
  out[3] = start & 0xFF;
  out[4] = count >> 8;
  out[5] = count & 0xFF;
  out[6] = count * 2;
  for (uint16_t i = 0; i < count; i++) {
    out[7 + 2 * i] = values[i] >> 8;
    out[8 + 2 * i] = values[i] & 0xFF;
  }
  return seal(out, 7 + 2 * count);
}

inline size_t readResponseLength(uint16_t count) { return 5 + 2 * count; }
constexpr size_t kWriteResponseLength = 8;
constexpr size_t kExceptionLength = 5;

// True once `len` bytes form a complete reply (normal or exception) to `function`.
inline bool complete(const uint8_t* frame, size_t len, uint8_t function, size_t expected) {
  if (len >= 2 && frame[1] == (function | 0x80)) return len >= kExceptionLength;
  return len >= expected;
}

inline bool parseRead(const uint8_t* frame, size_t len, uint8_t slave, uint16_t count,
                      uint16_t* regs) {
  if (len != readResponseLength(count) || !crcOk(frame, len)) return false;
  if (frame[0] != slave || frame[1] != 0x03 || frame[2] != count * 2) return false;
  for (uint16_t i = 0; i < count; i++) regs[i] = (frame[3 + 2 * i] << 8) | frame[4 + 2 * i];
  return true;
}

inline bool parseWrite(const uint8_t* frame, size_t len, uint8_t slave, uint16_t start,
                       uint16_t count) {
  if (len != kWriteResponseLength || !crcOk(frame, len)) return false;
  return frame[0] == slave && frame[1] == 0x10 && ((frame[2] << 8) | frame[3]) == start &&
         ((frame[4] << 8) | frame[5]) == count;
}

}  // namespace mb
