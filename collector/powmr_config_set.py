#!/usr/bin/env python3
"""Change a small whitelist of PowMr SP5K (SRNE) setpoints over Modbus.

Dry-run by default: reads the current values and prints the plan. Pass --apply
to write. Each write is fn 0x06 to ONE register, followed by a read-back; the
script stops at the first mismatch. After a successful write it asks the running
daemon (MQTT, <BASE_TOPIC>/config/refresh) to re-read the setpoints, so the
dashboard shows the new values without waiting for the daily snapshot.

Only registers that were perturbation-verified (docs/srne_config_registers.md)
are writable here, each with the range/step from the SP5K manual §5.2.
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

# key: (lcd param, register, scale, unit, min, max, step, label)
# Voltages are 12V-normalized x0.4 on this 48V bank (raw = V / 0.4).
WRITABLE = {
    "output_priority":    (1, 0xE204, 1.0, "", 0, 2, 1, "Output priority (0=PV1ST, 1=AC1ST, 2=BT1ST)"),
    "charge_priority":    (6, 0xE20F, 1.0, "", 0, 3, 1, "Charge src (0=PV1st,1=AC1st,2=hybrid,3=onlyPV)"),
    "battery_to_mains_v": (4, 0xE01B, 0.4, "V", 40.0, 52.0, 0.4, "Battery -> Mains (bypass)"),
    "mains_to_battery_v": (5, 0xE022, 0.4, "V", 48.0, 60.0, 0.4, "Mains -> Battery (release)"),
    "over_discharge_v":   (12, 0xE00D, 0.4, "V", 40.0, 52.0, 0.4, "Over-discharge (output off after [13] delay)"),
    "discharge_limit_v":  (15, 0xE00E, 0.4, "V", 40.0, 52.0, 0.4, "Discharge limit (immediate shutdown)"),
    "equalize_enable":    (16, 0xE206, 1.0, "", 0, 1, 1, "Equalization (0=DIS, 1=ENA)"),
    "equalize_time_min":  (18, 0xE011, 1.0, "min", 0, 600, 5, "Equalize duration"),
    "equalize_interval_d": (20, 0xE013, 1.0, "day", 0, 30, 1, "Equalize interval (fw max 30)"),
    "under_v_recovery_v": (35, 0xE00B, 0.4, "V", 44.0, 54.4, 0.4, "Under-V recovery"),
    "max_pv_charge_a":    (36, 0xE001, 0.1, "A", 0.0, 100.0, 1.0, "Max PV charger current"),
    "battery_recharge_v": (37, 0xE00A, 0.4, "V", 44.0, 54.0, 0.4, "Battery recharge voltage"),
}


def to_raw(key, value):
    _, _, scale, unit, lo, hi, step, _ = WRITABLE[key]
    if not lo <= value <= hi:
        raise ValueError(f"{key}={value}{unit} outside manual range {lo}..{hi}{unit}")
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
        plan[key] = float(val)
    return plan


def check_cross(current, plan):
    """Reject plans that would invert the switch hysteresis."""
    get = lambda k: plan.get(k, current[k])
    if get("battery_to_mains_v") >= get("mains_to_battery_v"):
        raise SystemExit("battery_to_mains_v must stay below mains_to_battery_v")
    if not get("discharge_limit_v") < get("over_discharge_v") < get("battery_to_mains_v"):
        raise SystemExit("need discharge_limit_v < over_discharge_v < battery_to_mains_v")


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
    wrote = False
    try:
        current, current_raw = {}, {}
        for key, (param, reg, scale, unit, *_rest, label) in WRITABLE.items():
            raw, st = read_reg(m, reg)
            if raw is None:
                raise SystemExit(f"could not read {key} ({hex(reg)}): {st}")
            current_raw[key], current[key] = raw, round(raw * scale, 2)
            mark = ""
            if key in plan:
                mark = f"  ->  {plan[key]} {unit}" + ("  (unchanged)" if raw_plan[key] == raw else "")
            print(f"[{param:02d}] {label:30} {current[key]} {unit}{mark}")

        check_cross(current, plan)
        todo = {k: r for k, r in raw_plan.items() if r != current_raw[k]}
        if not todo:
            print("\nnothing to write")
            return
        if not args.apply:
            print(f"\ndry run: {len(todo)} register(s) would change; re-run with --apply")
            return

        for key, raw in todo.items():
            reg = WRITABLE[key][1]
            m.write_holding_register(reg, raw)
            time.sleep(0.5)
            back, st = read_reg(m, reg)
            if back != raw:
                raise SystemExit(f"VERIFY FAILED {key} ({hex(reg)}): wrote {raw}, read {back} ({st})")
            print(f"wrote {key} = {plan[key]} (raw {raw}) ✓")
            wrote = True
    finally:
        m.disconnect()
        if wrote:  # also after a failed read-back: earlier registers did change
            request_refresh()


if __name__ == "__main__":
    main()
