#!/usr/bin/env python3
"""Change a small whitelist of PowMr SP5K (SRNE) setpoints over Modbus.

Dry-run by default: reads the current values and prints the plan. Pass --apply
to write. Each write is fn 0x06 to ONE register, followed by a read-back; the
script stops at the first mismatch. After a successful write it asks the running
daemon (MQTT, <BASE_TOPIC>/config/refresh) to re-read the setpoints, so the
dashboard shows the new values without waiting for the daily snapshot.

Only a whitelist is writable, each entry with the range/step from the SP5K manual
§5.2. Every register in it is attributed in docs/srne_config_registers.md: by a
perturbation test where the doc marks it CONFIRMED, otherwise by the SRNE protocol
name plus a matching value on the device LCD. Writes are ordered so the thresholds
never pass through an invalid combination, and all whitelisted registers are
re-read afterwards to catch the firmware clamping a neighbour.
Battery type [08] is deliberately NOT writable: changing it reloads presets and
wipes [04]/[05]/[17]/... (see the doc) — do that on the LCD, then re-run this.

Usage:
    ./powmr_config_set.py                         # show current whitelisted values
    ./powmr_config_set.py battery_to_mains_v=49.2 # dry run (plan only)
    ./powmr_config_set.py battery_to_mains_v=49.2 equalize_enable=0 --apply
"""
import os
import sys

# Same venv re-exec as powmr_config_poll.py (pysolarmanv5 lives in .venv).
_VENV_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv", "bin", "python")
if (os.path.exists(_VENV_PY)
        and os.path.abspath(sys.executable) != _VENV_PY
        and os.environ.get("_POWMR_REEXEC") != "1"):
    os.environ["_POWMR_REEXEC"] = "1"
    os.execv(_VENV_PY, [_VENV_PY, os.path.abspath(__file__), *sys.argv[1:]])

import argparse
import time

from powmr_config_poll import DEFAULT_IP, connect, read_reg

# Scale marker for HH:MM time registers (stored as hour*256+minute).
HHMM = "hhmm"

# key: (lcd param, register, scale, unit, min, max, step, label)
# Voltages are 12V-normalized x0.4 on this 48V bank (raw = V / 0.4).
WRITABLE = {
    "output_priority":    (1, 0xE204, 1.0, "", 0, 3, 1, "Output priority (0=PV1ST, 1=AC1ST, 2=BT1ST, 3=MIXLOD fw V2.31.04+)"),
    "charge_priority":    (6, 0xE20F, 1.0, "", 0, 3, 1, "Charge src (0=PV1st,1=AC1st,2=hybrid,3=onlyPV)"),
    "battery_to_mains_v": (4, 0xE01B, 0.4, "V", 40.0, 52.0, 0.4, "Battery -> Mains (bypass)"),
    "mains_to_battery_v": (5, 0xE022, 0.4, "V", 48.0, 60.0, 0.4, "Mains -> Battery (release)"),
    # Charge voltages, meant for battery type [08] = USER. Observed on the device: editing
    # boost drags float and equalize DOWN to it when they exceed it (see the doc). So boost
    # is the ceiling of the three here, and the writes are ordered to never exceed it.
    # Floors probed on fw V2.31.07 (2026-12-09): the device answers "illegal value" to
    # boost 52.8 V, equalize 52.8 V and float 52.4 V; float 52.8 V is accepted.
    "boost_v":            (9, 0xE008, 0.4, "V", 54.0, 58.4, 0.4, "Boost (absorption) voltage"),
    "float_v":            (11, 0xE009, 0.4, "V", 52.8, 58.4, 0.4, "Float voltage"),
    "equalize_v":         (17, 0xE007, 0.4, "V", 54.0, 58.4, 0.4, "Equalization voltage"),
    "over_discharge_v":   (12, 0xE00D, 0.4, "V", 40.0, 52.0, 0.4, "Over-discharge (output off after [13] delay)"),
    "undervolt_alarm_v":  (14, 0xE00C, 0.4, "V", 40.0, 52.0, 0.4, "Under-voltage alarm (warning only)"),
    "discharge_limit_v":  (15, 0xE00E, 0.4, "V", 40.0, 52.0, 0.4, "Discharge limit (immediate shutdown)"),
    "equalize_enable":    (16, 0xE206, 1.0, "", 0, 1, 1, "Equalization (0=DIS, 1=ENA)"),
    "equalize_time_min":  (18, 0xE011, 1.0, "min", 0, 600, 5, "Equalize duration"),
    "equalize_interval_d": (20, 0xE013, 1.0, "day", 0, 30, 1, "Equalize interval (fw max 30)"),
    "under_v_recovery_v": (35, 0xE00B, 0.4, "V", 44.0, 54.4, 0.4, "Under-V recovery"),
    "max_pv_charge_a":    (36, 0xE001, 0.1, "A", 0.0, 100.0, 1.0, "Max PV charger current"),
    "battery_recharge_v": (37, 0xE00A, 0.4, "V", 44.0, 54.0, 0.4, "Battery recharge voltage"),
    # Mapped by LCD perturbation on fw V2.31.07 (2026-12-09); ranges/steps as the LCD allows.
    "max_charge_a":       (7, 0xE20A, 0.1, "A", 0.0, 100.0, 5.0, "Max charging current (total)"),
    "boost_duration_min": (10, 0xE012, 1.0, "min", 5, 900, 5, "Max boost duration"),
    "over_discharge_delay_s": (13, 0xE010, 1.0, "s", 5, 50, 5, "Over-discharge delay"),
    "grid_charge_a":      (28, 0xE205, 0.1, "A", 0.0, 40.0, 5.0, "Grid charge current"),
    "tail_current_a":     (57, 0xE01C, 0.1, "A", 2.0, 10.0, 1.0, "Stop-charging (tail) current"),
    "hybrid_discharge_a": (78, 0xE021, 0.1, "A", 0.0, 100.0, 5.0, "Battery hybrid discharge current"),
    # [40]-[53] sectional charge/discharge windows: HH:MM stored as hour*256+minute.
    # [46]/[53] (the enables, 0xE02C/0xE033) are deliberately not writable here.
    **{f"window_{p}": (p, reg, HHMM, "", 0, 23 * 256 + 59, 1, label)
       for p, reg, label in [
           (40, 0xE026, "Charge window 1 start"), (41, 0xE027, "Charge window 1 end"),
           (42, 0xE028, "Charge window 2 start"), (43, 0xE029, "Charge window 2 end"),
           (44, 0xE02A, "Charge window 3 start"), (45, 0xE02B, "Charge window 3 end"),
           (47, 0xE02D, "Discharge window 1 start"), (48, 0xE02E, "Discharge window 1 end"),
           (49, 0xE02F, "Discharge window 2 start"), (50, 0xE030, "Discharge window 2 end"),
           (51, 0xE031, "Discharge window 3 start"), (52, 0xE032, "Discharge window 3 end"),
       ]},
}


def from_raw(key, raw):
    """Physical value of a raw register: a number, or "HH:MM" for time windows."""
    scale = WRITABLE[key][2]
    if scale == HHMM:
        return f"{raw >> 8:02d}:{raw & 0xFF:02d}"
    return round(raw * scale, 2)


# The inverter's own flooded preset floats at 55.2 V; nothing above that is a float voltage.
MAX_FLOAT_V = 55.2


def to_raw(key, value):
    _, _, scale, unit, lo, hi, step, _ = WRITABLE[key]
    if scale == HHMM:
        h, m = value
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError(f"{key}={h:02d}:{m:02d} is not a time of day")
        return h * 256 + m
    if not lo <= value <= hi:
        raise ValueError(f"{key}={value}{unit} outside allowed range {lo}..{hi}{unit}")
    steps = round((value - lo) / step)
    if abs(lo + steps * step - value) > 1e-6:
        raise ValueError(f"{key}={value}{unit} not on a {step}{unit} step from {lo}")
    return round(value / scale)


def parse_assignments(items):
    plan = {}
    for item in items:
        key, sep, val = item.partition("=")
        if not sep or key not in WRITABLE:
            raise SystemExit(f"bad assignment {item!r}; writable keys: {', '.join(WRITABLE)}")
        try:
            if WRITABLE[key][2] == HHMM:
                h, colon, m = val.partition(":")
                if not colon:
                    raise ValueError
                plan[key] = (int(h), int(m))
            else:
                plan[key] = float(val)
        except ValueError:
            raise SystemExit(f"bad value in {item!r}: expected {'HH:MM' if WRITABLE[key][2] == HHMM else 'a number'}")
    return plan


def cross_error(state):
    """Why a full set of values is unsafe, or None. `state` maps every WRITABLE key
    to its physical value."""
    s = state
    if not s["discharge_limit_v"] < s["over_discharge_v"]:
        return "need discharge_limit_v < over_discharge_v"
    if not s["battery_to_mains_v"] < s["mains_to_battery_v"]:
        return "need battery_to_mains_v < mains_to_battery_v"
    # [04] only acts in PV1ST (0) and BT1ST (2); under AC1ST/MIXLOD it is inert, so it
    # may sit below the over-discharge cut-off there.
    if s["output_priority"] in (0, 2) and not s["over_discharge_v"] < s["battery_to_mains_v"]:
        return ("with output_priority PV1ST/BT1ST, battery_to_mains_v must stay above "
                "over_discharge_v (else the output cuts off before it can switch to mains)")
    if not s["over_discharge_v"] < s["under_v_recovery_v"]:
        return "under_v_recovery_v must stay above over_discharge_v (output could never come back)"
    if not s["over_discharge_v"] < s["undervolt_alarm_v"]:
        return "undervolt_alarm_v must stay above over_discharge_v (the alarm should warn before the cut-off)"
    if not (s["float_v"] <= s["boost_v"] and s["equalize_v"] <= s["boost_v"]):
        return "need float_v <= boost_v and equalize_v <= boost_v (the firmware clamps both down to boost)"
    if s["float_v"] > MAX_FLOAT_V:
        return f"float_v above {MAX_FLOAT_V} V would hold a lead-acid bank at an absorption voltage for good"
    if not s["float_v"] > s["battery_recharge_v"]:
        return "float_v must stay above battery_recharge_v (float under the re-boost point makes boost and float cycle)"
    if not s["boost_v"] > s["under_v_recovery_v"]:
        return "boost_v must stay above under_v_recovery_v (the bank could never charge back to the recovery voltage)"
    # [05] only acts in PV1ST (0) and BT1ST (2), like [04]; under AC1ST/MIXLOD it is inert.
    if s["output_priority"] in (0, 2) and not s["boost_v"] >= s["mains_to_battery_v"]:
        return ("boost_v below mains_to_battery_v with a battery/PV-first output priority: once on mains "
                "the bank never reaches the release voltage, so the inverter stays on mains")
    if s["charge_priority"] == 3 and s["max_pv_charge_a"] <= 0:
        return "max_pv_charge_a=0 with charge_priority=3 (only PV) would stop all charging"
    return None


def check_cross(current, plan):
    """Reject plans whose END state is unsafe."""
    err = cross_error({**current, **plan})
    if err:
        raise SystemExit(err)


def write_order(current, todo_values):
    """Order the pending writes so the state stays valid after EACH one (raising
    [04] above [05] before [05] moves would invert the hysteresis for a moment).
    Returns the ordered keys, or raises if no such order exists."""
    state, pending, order = dict(current), dict(todo_values), []
    while pending:
        for key, value in pending.items():
            if cross_error({**state, key: value}) is None:
                state[key] = value
                order.append(key)
                del pending[key]
                break
        else:
            raise SystemExit("no write order keeps the thresholds valid at every step; "
                             f"apply in two runs ({', '.join(pending)} left)")
    return order


def request_refresh():
    """Ask the daemon to publish a fresh setpoint snapshot. Best effort: the write
    already succeeded, so a broker problem only costs a warning."""
    try:
        import paho.mqtt.publish as publish
        user = os.getenv("MQTT_USER")
        publish.single(
            f"{os.getenv('BASE_TOPIC', 'solar/inverter')}/config/refresh", "write",
            hostname=os.getenv("MQTT_HOST", "127.0.0.1"), port=int(os.getenv("MQTT_PORT", "1883")),
            auth={"username": user, "password": os.getenv("MQTT_PASS")} if user else None,
        )
        print("asked the daemon to refresh the dashboard snapshot")
    except Exception as e:
        print(f"could not request a snapshot refresh ({e}); use the dashboard's Refresh button",
              file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("assign", nargs="*", help="key=value (see WRITABLE)")
    ap.add_argument("--ip", default=DEFAULT_IP)
    ap.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    args = ap.parse_args()

    plan = parse_assignments(args.assign)
    raw_plan = {k: to_raw(k, v) for k, v in plan.items()}

    m = connect(args.ip)
    if not m:
        raise SystemExit("could not open a session (stick busy or offline); try again")
    wrote = False

    def read_all_raw():
        out = {}
        for key, (_param, reg, *_rest) in WRITABLE.items():
            raw, st = read_reg(m, reg)
            if raw is None:
                raise SystemExit(f"could not read {key} ({hex(reg)}): {st}")
            out[key] = raw
        return out

    try:
        current_raw = read_all_raw()
        current = {k: from_raw(k, r) for k, r in current_raw.items()}
        for key, (param, _reg, _scale, unit, *_rest, label) in WRITABLE.items():
            mark = ""
            if key in plan:
                mark = f"  ->  {from_raw(key, raw_plan[key])} {unit}" + ("  (unchanged)" if raw_plan[key] == current_raw[key] else "")
            print(f"[{param:02d}] {label:30} {current[key]} {unit}{mark}")

        if not plan:
            # Listing must work even when the device sits in a state the rules reject.
            err = cross_error(current)
            if err:
                print(f"\nWARNING, current state: {err}", file=sys.stderr)
            print("\nnothing to write")
            return
        check_cross(current, plan)
        todo = {k: r for k, r in raw_plan.items() if r != current_raw[k]}
        if not todo:
            print("\nnothing to write")
            return
        order = write_order(current, {k: plan[k] for k in todo})
        if not args.apply:
            print(f"\ndry run: {len(todo)} register(s) would change, in this order: "
                  f"{', '.join(order)}; re-run with --apply")
            return

        for key in order:
            raw, reg = todo[key], WRITABLE[key][1]
            wrote = True  # from here the register may have changed, verified or not
            m.write_holding_register(reg, raw)
            # A lost frame can make one read look illegal; retry before calling it a failure.
            for _ in range(3):
                time.sleep(0.5)
                back, st = read_reg(m, reg)
                if back == raw:
                    break
            if back != raw:
                raise SystemExit(f"VERIFY FAILED {key} ({hex(reg)}): wrote {raw}, read {back} ({st})")
            print(f"wrote {key} = {from_raw(key, raw)} (raw {raw}) ✓")

        # The firmware can clamp a neighbour when one threshold moves; a per-register
        # read-back would not see that.
        after = read_all_raw()
        drift = {k: (current_raw[k], after[k]) for k in WRITABLE
                 if after[k] != (todo[k] if k in todo else current_raw[k])}
        if drift:
            for k, (was, now) in drift.items():
                print(f"UNEXPECTED {k}: {from_raw(k, was)} -> {from_raw(k, now)} {WRITABLE[k][3]}", file=sys.stderr)
            raise SystemExit("other registers changed as a side effect; review them before going on")
    finally:
        m.disconnect()
        if wrote:
            request_refresh()


if __name__ == "__main__":
    main()
