"""Self-check for the register map parser, value decoding and setters.

    .venv/bin/python test_sandi_bridge.py
"""

from sandi_bridge import (
    MAP_H, WriteRejected, block_of, build_write, check_write_response, decode, encode, load_map,
)

blocks, regs = load_map(MAP_H.read_text())
by_key = {r.key: r for r in regs}

# Every row parsed; each register except the two buttons inside a polled block.
assert len(blocks) == 13
assert len(regs) == MAP_H.read_text().count('{"')
assert {r.key for r in regs if not block_of(r, blocks)} == {"force_eq", "exit_fault"}
assert {r.kind for r in regs if r.key in ("force_eq", "exit_fault")} == {"kButton"}

bv = by_key["battery_voltage"]
assert (bv.addr, bv.fmt, bv.scale, bv.unit, bv.dclass) == (277, "kS16", 0.1, "V", "voltage")
assert by_key["mode"].options[3] == "Off-grid"  # SANDI_MODES macro expanded
assert by_key["op2_output"].options == ("Prohibit", "Allow")  # commas inside quotes
assert block_of(by_key["output_priority"], blocks).settings

# Values read from a real unit through the datalogger (protocol 4).
cache = {201: 3, 277: 521, 278: 238, 280: 79, 253: 5001, 353: 1546, 600: 0}
assert decode(by_key["mode"], cache) == "Off-grid"
assert decode(by_key["battery_voltage"], cache) == 52.1
assert decode(by_key["battery_current"], cache) == 23.8
assert decode(by_key["battery_soc"], cache) == 79
assert decode(by_key["output_frequency"], cache) == 50.01
assert decode(by_key["pv1_power"], cache) == 1546
assert decode(by_key["output_mode"], cache) == "Single"

# Signed, 32-bit and unlabelled raw values.
assert decode(by_key["battery_current"], {278: 0xFFF6}) == -1.0
assert decode(by_key["energy_total"], {703: 1, 704: 0x86A0}) == 1000.0
assert decode(by_key["battery_type"], {630: 3}) == "3"  # empty label slot
assert decode(by_key["battery_type"], {630: 99}) == "99"

# Commands: the encoding cases from the sketch's host_test.cpp.
assert encode(by_key["float_voltage"], "56") == 560
assert encode(by_key["float_voltage"], "54.0") == 540
for bad in ("63", "56V", "", "nan", "inf", "-1"):
    assert encode(by_key["float_voltage"], bad) is None, bad
assert encode(by_key["ac_cutoff_voltage"], "57.2") == 572
assert encode(by_key["max_charging_current"], "150") == 1500
assert encode(by_key["max_ac_charging_current"], "10") == 100
assert encode(by_key["output_priority"], "SBU") == 2
assert encode(by_key["output_priority"], "OFF") is None  # primary priority cannot be off
assert encode(by_key["output_priority_2"], "OFF") == 0
assert encode(by_key["charger_priority"], "OSO") == 3
assert encode(by_key["charger_priority"], "oso") is None
assert encode(by_key["charger_priority_2_start"], "2330") == 2330
assert encode(by_key["charger_priority_2_start"], "2360") is None
assert encode(by_key["charger_priority_2_start"], "2400") is None
assert encode(by_key["exit_fault"], "PRESS") == 1
assert encode(by_key["exit_fault"], "1") is None
assert encode(by_key["battery_type"], "LiB") is None  # read-only on purpose
assert encode(by_key["battery_voltage"], "52") is None

# Write frames copied from the examples in the inverter's protocol document.
request = build_write(1, 606, 2200)
assert request == bytes([0x01, 0x10, 0x02, 0x5E, 0x00, 0x01, 0x02, 0x08, 0x98, 0x8E, 0x84])
check_write_response(bytes([0x01, 0x10, 0x02, 0x5E, 0x00, 0x01, 0x61, 0xA3]), request)
for bad in (
    bytes([0x01, 0x10, 0x02, 0x5F, 0x00, 0x01, 0x30, 0x63]),  # other register
    bytes([0x01, 0x10, 0x02, 0x5E, 0x00, 0x01, 0x61, 0xA4]),  # bad CRC
    b"",
):
    try:
        check_write_response(bad, request)
    except WriteRejected:
        raise AssertionError("not an exception frame")
    except ValueError:
        pass
    else:
        raise AssertionError(f"accepted {bad.hex()}")
try:
    check_write_response(bytes([0x01, 0x90, 0x03, 0x0C, 0x01]), request)
except WriteRejected as err:
    assert "exception 3" in str(err)
else:
    raise AssertionError("exception frame accepted")

print("ok")
