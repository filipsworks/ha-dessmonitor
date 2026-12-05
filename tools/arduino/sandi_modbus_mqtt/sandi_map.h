// Register map for Sandi/Anenji inverters that speak "Modbus_RTU Communication
// Description, Version 1.0, November 2024" (protocol number 3-6 in register 184).
// This is the map behind DessMonitor devcode 6544. It is NOT the older SMG-II map
// (battery at 215, settings at 300+): writing these addresses to an SMG-II unit
// would change unrelated settings, so the sketch checks register 184 first.
//
// Pure C++ with no Arduino dependencies, so test/host_test.cpp can check it on a PC.
#pragma once

#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

namespace sandi {

enum Kind : uint8_t { kSensor, kNumber, kSelect, kButton };
enum Fmt : uint8_t { kU16, kS16, kU32, kHhmm };

struct Reg {
  const char* key;
  const char* name;
  uint16_t addr;
  Fmt fmt;
  float scale;
  const char* unit;    // nullptr: no unit
  const char* dclass;  // Home Assistant device_class, nullptr: none
  Kind kind;
  float min;  // kNumber: lowest value in `unit`; kSelect: lowest raw value; kButton: raw value written
  float max;  // kNumber: highest value in `unit`; kSelect: highest raw value
  float step;
  const char* options;  // comma separated labels, label index == raw value, "" == not valid
};

struct Block {
  uint16_t start;
  uint16_t count;
  bool settings;  // polled slowly and after writes
};

// Each read covers whole values only and skips reserved and write-only addresses:
// the inverter answers a misaligned read with all zeros.
constexpr Block kBlocks[] = {
    {100, 2, false}, {104, 2, false}, {201, 7, false},  {226, 6, false}, {252, 5, false},
    {277, 5, false}, {302, 4, false}, {338, 16, false}, {384, 8, false}, {702, 3, false},
    {600, 12, true}, {630, 26, true}, {677, 1, true},
};
constexpr size_t kBlockCount = sizeof(kBlocks) / sizeof(kBlocks[0]);

constexpr uint16_t kProtocolAddr = 184;
constexpr uint16_t kSerialAddr = 186;
constexpr uint16_t kSerialRegs = 12;

#define SANDI_MODES "Power on,Standby,Mains,Off-grid,Bypass,Charging,Fault"
#define SANDI_OUT_PRIO "OFF,SUB,SBU,SUF"
#define SANDI_CHG_PRIO "OFF,SOF,SNU,OSO,SOR"
#define SANDI_BAT_TYPE "AGM,FLD,USER,,Li2,,Li4,,LiB"
#define SANDI_OUT_MODE "Single,Parallel,3P-P1,3P-P2,3P-P3,Split-P1,Split-P2"

// Number limits follow the ANJ-HHS manual ranges already used for DessMonitor
// devcode 6544 (custom_components/dessmonitor/device_support/devcode_6544.py).
// The inverter still rejects cross-field violations (e.g. float > bulk) itself.
constexpr Reg kRegs[] = {
    // key, name, addr, fmt, scale, unit, device_class, kind, min, max, step, options
    {"fault_code", "Fault code", 100, kU32, 1, nullptr, nullptr, kSensor, 0, 0, 0, nullptr},
    {"warning_code", "Warning code", 104, kU32, 1, nullptr, nullptr, kSensor, 0, 0, 0, nullptr},
    {"mode", "Operating mode", 201, kU16, 1, nullptr, nullptr, kSensor, 0, 0, 0, SANDI_MODES},
    {"grid_current", "Grid current", 202, kS16, 0.1f, "A", "current", kSensor, 0, 0, 0, nullptr},
    {"grid_frequency", "Grid frequency", 203, kS16, 0.01f, "Hz", "frequency", kSensor, 0, 0, 0, nullptr},
    {"grid_power", "Grid power", 204, kS16, 1, "W", "power", kSensor, 0, 0, 0, nullptr},
    {"grid_apparent_power", "Grid apparent power", 205, kS16, 1, "VA", "apparent_power", kSensor, 0, 0, 0, nullptr},
    {"grid_charging_power", "Grid charging power", 206, kS16, 1, "W", "power", kSensor, 0, 0, 0, nullptr},
    {"inverter_current", "Inverter current", 226, kS16, 0.1f, "A", "current", kSensor, 0, 0, 0, nullptr},
    {"inverter_frequency", "Inverter frequency", 227, kS16, 0.01f, "Hz", "frequency", kSensor, 0, 0, 0, nullptr},
    {"inverter_power", "Inverter power", 228, kS16, 1, "W", "power", kSensor, 0, 0, 0, nullptr},
    {"inverter_charging_current", "Inverter charging current", 230, kS16, 0.1f, "A", "current", kSensor, 0, 0, 0, nullptr},
    {"inverter_temperature", "Inverter temperature", 231, kS16, 1, "°C", "temperature", kSensor, 0, 0, 0, nullptr},
    {"output_current", "Output current", 252, kS16, 0.1f, "A", "current", kSensor, 0, 0, 0, nullptr},
    {"output_frequency", "Output frequency", 253, kS16, 0.01f, "Hz", "frequency", kSensor, 0, 0, 0, nullptr},
    {"output_power", "Output power", 254, kS16, 1, "W", "power", kSensor, 0, 0, 0, nullptr},
    {"output_apparent_power", "Output apparent power", 255, kS16, 1, "VA", "apparent_power", kSensor, 0, 0, 0, nullptr},
    {"load_percent", "Load", 256, kS16, 1, "%", nullptr, kSensor, 0, 0, 0, nullptr},
    {"battery_voltage", "Battery voltage", 277, kS16, 0.1f, "V", "voltage", kSensor, 0, 0, 0, nullptr},
    {"battery_current", "Battery current", 278, kS16, 0.1f, "A", "current", kSensor, 0, 0, 0, nullptr},
    {"battery_power", "Battery power", 279, kS16, 1, "W", "power", kSensor, 0, 0, 0, nullptr},
    {"battery_soc", "Battery SOC", 280, kU16, 1, "%", "battery", kSensor, 0, 0, 0, nullptr},
    {"dcdc_temperature", "DC-DC temperature", 281, kS16, 1, "°C", "temperature", kSensor, 0, 0, 0, nullptr},
    {"pv_power", "PV power", 302, kS16, 1, "W", "power", kSensor, 0, 0, 0, nullptr},
    {"pv_charging_power", "PV charging power", 303, kS16, 1, "W", "power", kSensor, 0, 0, 0, nullptr},
    {"pv_charging_current", "PV charging current", 304, kS16, 0.1f, "A", "current", kSensor, 0, 0, 0, nullptr},
    {"pv_temperature", "PV temperature", 305, kS16, 1, "°C", "temperature", kSensor, 0, 0, 0, nullptr},
    {"grid_voltage", "Grid voltage", 338, kS16, 0.1f, "V", "voltage", kSensor, 0, 0, 0, nullptr},
    {"inverter_voltage", "Inverter voltage", 342, kS16, 0.1f, "V", "voltage", kSensor, 0, 0, 0, nullptr},
    {"output_voltage", "Output voltage", 346, kS16, 0.1f, "V", "voltage", kSensor, 0, 0, 0, nullptr},
    {"pv1_voltage", "PV1 voltage", 351, kS16, 0.1f, "V", "voltage", kSensor, 0, 0, 0, nullptr},
    {"pv1_current", "PV1 current", 352, kS16, 0.1f, "A", "current", kSensor, 0, 0, 0, nullptr},
    {"pv1_power", "PV1 power", 353, kS16, 1, "W", "power", kSensor, 0, 0, 0, nullptr},
    {"output2_voltage", "Output 2 voltage", 384, kS16, 0.1f, "V", "voltage", kSensor, 0, 0, 0, nullptr},
    {"output2_current", "Output 2 current", 385, kS16, 0.1f, "A", "current", kSensor, 0, 0, 0, nullptr},
    {"output2_power", "Output 2 power", 386, kS16, 1, "W", "power", kSensor, 0, 0, 0, nullptr},
    {"output2_load", "Output 2 load", 388, kS16, 1, "%", nullptr, kSensor, 0, 0, 0, nullptr},
    {"pv2_voltage", "PV2 voltage", 389, kS16, 0.1f, "V", "voltage", kSensor, 0, 0, 0, nullptr},
    {"pv2_current", "PV2 current", 390, kS16, 0.1f, "A", "current", kSensor, 0, 0, 0, nullptr},
    {"pv2_power", "PV2 power", 391, kS16, 1, "W", "power", kSensor, 0, 0, 0, nullptr},
    {"energy_today", "PV energy today", 702, kU16, 0.01f, "kWh", "energy", kSensor, 0, 0, 0, nullptr},
    {"energy_total", "PV energy total", 703, kU32, 0.01f, "kWh", "energy", kSensor, 0, 0, 0, nullptr},

    {"output_mode", "Output mode", 600, kU16, 1, nullptr, nullptr, kSensor, 0, 0, 0, SANDI_OUT_MODE},
    {"output_priority", "Output priority", 601, kU16, 1, nullptr, nullptr, kSelect, 1, 3, 0, SANDI_OUT_PRIO},
    {"output_priority_2", "Secondary output priority", 602, kU16, 1, nullptr, nullptr, kSelect, 0, 3, 0, SANDI_OUT_PRIO},
    {"output_priority_2_start", "Secondary output priority start HHMM", 603, kHhmm, 1, nullptr, nullptr, kNumber, 0, 2359, 1, nullptr},
    {"output_priority_2_end", "Secondary output priority end HHMM", 604, kHhmm, 1, nullptr, nullptr, kNumber, 0, 2359, 1, nullptr},
    {"output_priority_now", "Output priority now", 605, kU16, 1, nullptr, nullptr, kSensor, 0, 0, 0, SANDI_OUT_PRIO},
    {"output_voltage_setting", "Output voltage setting", 606, kU16, 0.1f, "V", "voltage", kSensor, 0, 0, 0, nullptr},
    {"output_frequency_setting", "Output frequency setting", 607, kU16, 0.01f, "Hz", "frequency", kSensor, 0, 0, 0, nullptr},
    {"op2_overload_alarm", "OP2 overload alarm", 608, kU16, 1, "%", nullptr, kNumber, 10, 100, 1, nullptr},
    {"op2_output", "OP2 output", 609, kU16, 1, nullptr, nullptr, kSelect, 0, 1, 0, "Prohibit,Allow"},
    {"op2_start_hour", "OP2 start hour", 610, kU16, 1, "h", nullptr, kNumber, 0, 23, 1, nullptr},
    {"op2_end_hour", "OP2 end hour", 611, kU16, 1, "h", nullptr, kNumber, 0, 23, 1, nullptr},
    {"battery_type", "Battery type", 630, kU16, 1, nullptr, nullptr, kSensor, 0, 0, 0, SANDI_BAT_TYPE},
    {"battery_overvoltage", "Battery overvoltage protection", 631, kU16, 0.1f, "V", "voltage", kSensor, 0, 0, 0, nullptr},
    {"charger_priority", "Charger priority", 632, kU16, 1, nullptr, nullptr, kSelect, 1, 4, 0, SANDI_CHG_PRIO},
    {"charger_priority_2", "Secondary charger priority", 633, kU16, 1, nullptr, nullptr, kSelect, 0, 4, 0, SANDI_CHG_PRIO},
    {"charger_priority_2_start", "Secondary charger priority start HHMM", 634, kHhmm, 1, nullptr, nullptr, kNumber, 0, 2359, 1, nullptr},
    {"charger_priority_2_end", "Secondary charger priority end HHMM", 635, kHhmm, 1, nullptr, nullptr, kNumber, 0, 2359, 1, nullptr},
    {"charger_priority_now", "Charger priority now", 636, kU16, 1, nullptr, nullptr, kSensor, 0, 0, 0, SANDI_CHG_PRIO},
    {"max_charging_voltage", "Max charging voltage", 637, kU16, 0.1f, "V", "voltage", kNumber, 48, 62, 0.1f, nullptr},
    {"float_voltage", "Float voltage", 638, kU16, 0.1f, "V", "voltage", kNumber, 48, 62, 0.1f, nullptr},
    {"cv_to_float_time", "CV to float waiting time", 639, kU16, 1, "min", nullptr, kNumber, 0, 900, 1, nullptr},
    {"max_charging_current", "Max charging current", 640, kU16, 0.1f, "A", "current", kNumber, 10, 160, 1, nullptr},
    {"max_ac_charging_current", "Max AC charging current", 641, kU16, 0.1f, "A", "current", kNumber, 5, 120, 1, nullptr},
    {"max_discharge_current", "Max discharge current", 642, kU16, 1, "A", "current", kNumber, 0, 500, 1, nullptr},
    {"ac_recovery_voltage", "AC mode battery recovery voltage", 643, kU16, 0.1f, "V", "voltage", kNumber, 0, 62, 0.1f, nullptr},
    {"ac_cutoff_voltage", "AC mode battery cut-off voltage", 644, kU16, 0.1f, "V", "voltage", kNumber, 44, 57.2f, 0.1f, nullptr},
    {"op1_cutoff_voltage", "Off-grid OP1 cut-off voltage", 645, kU16, 0.1f, "V", "voltage", kNumber, 40, 54, 0.1f, nullptr},
    {"offgrid_cutoff_voltage", "Off-grid cut-off voltage", 646, kU16, 0.1f, "V", "voltage", kNumber, 40, 54, 0.1f, nullptr},
    {"ac_cutoff_soc", "AC mode cut-off SOC", 647, kU16, 1, "%", nullptr, kNumber, 5, 96, 1, nullptr},
    {"ac_recovery_soc", "AC mode recovery SOC", 648, kU16, 1, "%", nullptr, kNumber, 10, 100, 1, nullptr},
    {"op1_cutoff_soc", "Off-grid OP1 cut-off SOC", 649, kU16, 1, "%", nullptr, kNumber, 0, 95, 1, nullptr},
    {"offgrid_cutoff_soc", "Off-grid cut-off SOC", 650, kU16, 1, "%", nullptr, kNumber, 0, 95, 1, nullptr},
    {"eq_mode", "Battery Eq mode", 651, kU16, 1, nullptr, nullptr, kSelect, 0, 1, 0, "Disable,Enable"},
    {"eq_voltage", "Eq charging voltage", 652, kU16, 0.1f, "V", "voltage", kNumber, 48, 62, 0.1f, nullptr},
    {"eq_time", "Eq time", 653, kU16, 1, "min", nullptr, kNumber, 0, 900, 5, nullptr},
    {"eq_timeout", "Eq timeout", 654, kU16, 1, "min", nullptr, kNumber, 0, 900, 5, nullptr},
    {"eq_interval", "Eq interval", 655, kU16, 1, "d", nullptr, kNumber, 1, 90, 1, nullptr},
    {"input_mode", "Input mode", 677, kU16, 1, nullptr, nullptr, kSelect, 0, 2, 0, "APL,UPS,GNT"},

    {"force_eq", "Force Eq charge", 656, kU16, 1, nullptr, nullptr, kButton, 1, 1, 0, nullptr},
    {"exit_fault", "Exit fault lock", 695, kU16, 1, nullptr, nullptr, kButton, 1, 1, 0, nullptr},
};
constexpr size_t kRegCount = sizeof(kRegs) / sizeof(kRegs[0]);

inline uint16_t words(const Reg& r) { return r.fmt == kU32 ? 2 : 1; }

// Index into kBlocks that holds the whole value, or -1 (buttons are write-only).
inline int blockOf(const Reg& r) {
  for (size_t i = 0; i < kBlockCount; i++) {
    if (r.addr >= kBlocks[i].start && r.addr + words(r) <= kBlocks[i].start + kBlocks[i].count) {
      return (int)i;
    }
  }
  return -1;
}

inline const Reg* find(const char* key) {
  for (size_t i = 0; i < kRegCount; i++) {
    if (strcmp(kRegs[i].key, key) == 0) return &kRegs[i];
  }
  return nullptr;
}

// Copies the label for `raw` into out. False when raw has no label.
inline bool label(const char* options, int raw, char* out, size_t outLen) {
  if (!options || raw < 0) return false;
  const char* p = options;
  for (int i = 0; i < raw; i++) {
    p = strchr(p, ',');
    if (!p) return false;
    p++;
  }
  size_t len = strcspn(p, ",");
  if (len == 0 || len >= outLen) return false;
  memcpy(out, p, len);
  out[len] = '\0';
  return true;
}

inline int decimals(float scale) { return scale < 0.05f ? 2 : scale < 0.5f ? 1 : 0; }

// Validates a command payload from MQTT and converts it to the raw register value.
inline bool encode(const Reg& r, const char* text, uint16_t* raw) {
  if (r.kind == kButton) {
    if (strcmp(text, "PRESS") != 0) return false;
    *raw = (uint16_t)r.min;
    return true;
  }
  if (r.kind == kSelect) {
    char buf[16];
    for (int v = (int)r.min; v <= (int)r.max; v++) {
      if (label(r.options, v, buf, sizeof buf) && strcmp(buf, text) == 0) {
        *raw = (uint16_t)v;
        return true;
      }
    }
    return false;
  }
  if (r.kind != kNumber || !*text) return false;
  char* end = nullptr;
  double value = strtod(text, &end);
  if (*end != '\0' || !isfinite(value)) return false;
  long v = lround(value / r.scale);
  if (v < lround(r.min / r.scale) || v > lround(r.max / r.scale)) return false;
  if (r.fmt == kHhmm && v % 100 > 59) return false;
  *raw = (uint16_t)v;
  return true;
}

}  // namespace sandi
