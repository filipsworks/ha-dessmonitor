// Host self-check for the Modbus framing and the register map.
//   c++ -std=c++17 -Wall -Wextra -o test/host_test test/host_test.cpp && ./test/host_test
#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "../modbus_rtu.h"
#include "../sandi_map.h"

using namespace sandi;

static void framing() {
  // Frames copied from the examples in the inverter's protocol document.
  uint8_t frame[16];
  const uint8_t readReq[] = {0x01, 0x03, 0x00, 0xCA, 0x00, 0x03, 0x25, 0xF5};
  assert(mb::buildRead(frame, 1, 202, 3) == sizeof readReq);
  assert(memcmp(frame, readReq, sizeof readReq) == 0);

  const uint8_t readResp[] = {0x01, 0x03, 0x06, 0x00, 0x32, 0x13, 0x88, 0x04, 0xB0, 0x9F, 0x6B};
  uint16_t regs[3];
  assert(mb::complete(readResp, sizeof readResp, 0x03, mb::readResponseLength(3)));
  assert(mb::parseRead(readResp, sizeof readResp, 1, 3, regs));
  assert(regs[0] == 50 && regs[1] == 5000 && regs[2] == 1200);
  assert(!mb::parseRead(readResp, sizeof readResp, 2, 3, regs));  // wrong slave
  assert(!mb::parseRead(readResp, sizeof readResp, 1, 2, regs));  // wrong count
  uint8_t corrupt[sizeof readResp];
  memcpy(corrupt, readResp, sizeof readResp);
  corrupt[4] ^= 1;
  assert(!mb::parseRead(corrupt, sizeof corrupt, 1, 3, regs));

  const uint8_t writeReq[] = {0x01, 0x10, 0x02, 0x5E, 0x00, 0x01, 0x02, 0x08, 0x98, 0x8E, 0x84};
  const uint16_t value = 2200;
  assert(mb::buildWrite(frame, 1, 606, &value, 1) == sizeof writeReq);
  assert(memcmp(frame, writeReq, sizeof writeReq) == 0);

  const uint8_t writeResp[] = {0x01, 0x10, 0x02, 0x5E, 0x00, 0x01, 0x61, 0xA3};
  assert(mb::parseWrite(writeResp, sizeof writeResp, 1, 606, 1));
  assert(!mb::parseWrite(writeResp, sizeof writeResp, 1, 607, 1));

  uint8_t exception[5] = {0x01, 0x90, 0x03};
  mb::seal(exception, 3);
  assert(mb::complete(exception, 5, 0x10, mb::kWriteResponseLength));
  assert(!mb::complete(exception, 4, 0x10, mb::kWriteResponseLength));
  assert(!mb::parseWrite(exception, 5, 1, 606, 1));
}

static void registerMap() {
  for (const Reg& r : kRegs) {
    assert(find(r.key) == &r);  // keys are unique
    if (r.kind == kButton) {
      assert(blockOf(r) < 0);
      continue;
    }
    assert(blockOf(r) >= 0);  // every readable value is inside a polled block
    if (r.kind == kNumber) assert(r.min < r.max && r.step > 0);
    if (r.kind == kSelect) {
      char text[16];
      for (int v = (int)r.min; v <= (int)r.max; v++) assert(label(r.options, v, text, sizeof text));
    }
  }
  for (size_t i = 0; i < kBlockCount; i++) {
    assert(kBlocks[i].count <= mb::kMaxRegs);
    assert(kBlocks[i].start >= 100 && kBlocks[i].start + kBlocks[i].count <= 705);  // cache bounds
  }
}

static void encoding() {
  uint16_t raw = 0;
  assert(encode(*find("float_voltage"), "56", &raw) && raw == 560);
  assert(encode(*find("float_voltage"), "54.0", &raw) && raw == 540);
  assert(!encode(*find("float_voltage"), "63", &raw));
  assert(!encode(*find("float_voltage"), "56V", &raw));
  assert(!encode(*find("float_voltage"), "", &raw));
  assert(!encode(*find("float_voltage"), "nan", &raw));
  assert(encode(*find("ac_cutoff_voltage"), "57.2", &raw) && raw == 572);
  assert(encode(*find("max_charging_current"), "150", &raw) && raw == 1500);
  assert(encode(*find("max_ac_charging_current"), "10", &raw) && raw == 100);
  assert(encode(*find("output_priority"), "SBU", &raw) && raw == 2);
  assert(!encode(*find("output_priority"), "OFF", &raw));  // primary priority cannot be off
  assert(encode(*find("output_priority_2"), "OFF", &raw) && raw == 0);
  assert(encode(*find("charger_priority"), "OSO", &raw) && raw == 3);
  assert(!encode(*find("charger_priority"), "oso", &raw));
  assert(encode(*find("charger_priority_2_start"), "2330", &raw) && raw == 2330);
  assert(!encode(*find("charger_priority_2_start"), "2360", &raw));
  assert(!encode(*find("charger_priority_2_start"), "2400", &raw));
  assert(encode(*find("exit_fault"), "PRESS", &raw) && raw == 1);
  assert(!encode(*find("exit_fault"), "1", &raw));

  char text[16];
  assert(label(SANDI_BAT_TYPE, 8, text, sizeof text) && strcmp(text, "LiB") == 0);
  assert(!label(SANDI_BAT_TYPE, 3, text, sizeof text));
  assert(!label(SANDI_BAT_TYPE, 9, text, sizeof text));
  assert(decimals(1) == 0 && decimals(0.1f) == 1 && decimals(0.01f) == 2);
}

int main() {
  framing();
  registerMap();
  encoding();
  puts("ok");
  return 0;
}
