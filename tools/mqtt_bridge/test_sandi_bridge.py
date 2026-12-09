"""Self-check for the register map parser and value decoding.

    .venv/bin/python test_sandi_bridge.py
"""

from sandi_bridge import MAP_H, block_of, decode, load_map

blocks, regs = load_map(MAP_H.read_text())
by_key = {r.key: r for r in regs}

# Every readable row parsed, buttons dropped, each register inside a polled block.
assert len(blocks) == 13
assert "force_eq" not in by_key and "exit_fault" not in by_key
assert all(block_of(r, blocks) for r in regs)
assert len(regs) == MAP_H.read_text().count('{"') - 2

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

print("ok")
