#!/usr/bin/env python3
"""PowMon collector v3: sample fast, publish honest aggregates.

Why this replaces the one-shot poll in powmr_daemon.py
------------------------------------------------------
A hybrid inverter's power flows are not slow signals. Whenever the battery
cannot absorb the array (full, weak, or cut off by its BMS) the charger backs
off and retries, and PV power swings between zero and full within a minute.
One instantaneous reading every 10 s of that is aliasing: the chart shows
noise, not production.

So this collector separates SAMPLING from PUBLISHING:

    sampler   one persistent Solarman V5 session, one frame per SAMPLE_INTERVAL
              (1 s). A frame is both live blocks or nothing — never a partial.
    window    every POLL_INTERVAL (10 s) the frames collected since the last
              publish are reduced to one state message: the MEAN of every
              analog value, the LAST value of states and counters, plus the
              min/max of PV power so the envelope is not thrown away.
    rolling   a 5 min view over the same frames: average PV power, how often
              the inverter changed mode, how far the battery voltage swung,
              how much of the time the array was idle in daylight, and how
              many reads the stick answered.

The MQTT contract is unchanged (<BASE>/state JSON, same keys, HA discovery,
<BASE>/config snapshots); the keys just carry window means now, and a few are
new. Nothing is published for a window in which no frame was read, so a dead
link shows as a gap (and "unavailable" in HA after expire_after), never as
invented zeros.

Config (env): everything powmr_daemon.py takes, plus
    SAMPLE_INTERVAL (1)     seconds between frames
    ENERGY_INTERVAL (30)    seconds between reads of the energy counters

Run:
    python powmon_collector.py            # loop forever
    python powmon_collector.py --dry-run  # print state payloads, no MQTT
"""
import argparse, json, os, signal, sys, time
from collections import deque

from pysolarmanv5 import PySolarmanV5

import powmr_poll as P     # register map and decode
import powmr_daemon as D   # MQTT session, HA discovery, setpoint snapshots

SAMPLE_INTERVAL = float(os.getenv("SAMPLE_INTERVAL", "1"))
ENERGY_INTERVAL = float(os.getenv("ENERGY_INTERVAL", "30"))
PUBLISH_INTERVAL = D.INTERVAL
ROLLING = 300            # seconds covered by the *_5m fields
READ_TIMEOUT = 4         # the stick stalls ~3 s while it serves its own cloud poll
RECONNECT_AFTER = 3      # consecutive failed frames before the session is rebuilt
PV_DAYLIGHT_V = 100      # array voltage above which the sun is up
PV_IDLE_A = 0.3          # array current below which it is producing nothing

# Published as the last frame's value; every other numeric field is a window mean.
LAST = {"battery_soc", "charge_state", "machine_state", "charge_state_txt", "machine_state_txt"}
DECIMALS = {"W": 0, "VA": 0, "%": 0, "V": 1, "A": 2, "C": 1, "Hz": 2}
UNIT = {key: unit for key, _scale, unit, _signed in P.FIELDS.values()}
UNIT["battery_power"] = "W"

# New entities, added to the discovery payload powmr_daemon builds.
M = "measurement"
D.SENSORS.update({
    "pv_power_5m":              ("PV Power (5 min avg)", "W", "power", M),
    "pv_power_min":             ("PV Power (window min)", "W", "power", M),
    "pv_power_max":             ("PV Power (window max)", "W", "power", M),
    "pv_idle_pct_5m":           ("PV Idle in Daylight (5 min)", "%", None, M),
    "mode_changes_5m":          ("Mode Changes (5 min)", None, None, M),
    "battery_voltage_swing_5m": ("Battery Voltage Swing (5 min)", "V", "voltage", M),
    "link_ok_pct_5m":           ("Datalogger Link Quality (5 min)", "%", None, M),
    "samples":                  ("Samples per Publish", None, None, M),
})
D.DIAGNOSTIC.update({"pv_power_min", "pv_power_max", "pv_idle_pct_5m", "mode_changes_5m",
                     "battery_voltage_swing_5m", "link_ok_pct_5m", "samples"})
D.ORIGIN.update(name="powmon_collector", sw="3.0")


class Link:
    """The persistent session to the datalogger. Every read either returns data
    or None; after RECONNECT_AFTER failed frames in a row the session is rebuilt,
    backing off up to 30 s while the stick stays unreachable."""

    def __init__(self):
        self.m = None
        self.fails = 0
        self.retry_at = 0.0
        self.backoff = 1.0

    def _open(self):
        if self.m is not None:
            return True
        if time.monotonic() < self.retry_at:
            return False
        try:
            self.m = PySolarmanV5(P.IP, P.SERIAL, port=P.PORT, mb_slave_id=1,
                                  socket_timeout=READ_TIMEOUT)
            self.fails = 0
            print(f"[link] connected {P.IP}:{P.PORT}")
            return True
        except Exception as e:
            print(f"[link] connect failed: {e!r}; retry in {self.backoff:.0f}s", file=sys.stderr)
            self.retry_at = time.monotonic() + self.backoff
            self.backoff = min(self.backoff * 2, 30)
            return False

    def close(self):
        if self.m is not None:
            try:
                self.m.disconnect()
            except Exception:
                pass
            self.m = None

    def _read(self, start, count):
        if not self._open():
            return None
        try:
            r = self.m.read_holding_registers(start, count)
            if len(r) != count:
                raise ValueError(f"{len(r)} registers, wanted {count}")
            self.fails = 0
            self.backoff = 1.0
            return r
        except Exception as e:
            self.fails += 1
            if self.fails >= RECONNECT_AFTER:
                print(f"[link] {self.fails} failed reads ({e!r}); reconnecting", file=sys.stderr)
                self.close()
            return None

    def frame(self):
        """One coherent sample: every live block, read back to back, or None."""
        raw = {}
        for start, count in P.BLOCKS:
            r = self._read(start, count)
            if r is None:
                return None
            raw.update({start + i: v for i, v in enumerate(r)})
        f = P.decode(raw)
        # A frame that decodes to nonsense is a corrupted read, not a measurement.
        # No lower bound on battery voltage: with battery type [08] = NoBatt
        # (firmware V2.31.04+) the open terminals read 1-2 V and that is real.
        if not (0 <= f["battery_voltage"] <= 70 and f["machine_state"] in P.MACHINE_STATE):
            print(f"[link] implausible frame dropped: batV={f['battery_voltage']} "
                  f"state={f['machine_state']}", file=sys.stderr)
            return None
        return f

    def energy(self):
        return P.decode_energy(self._read(*P.ENERGY_BLOCK))


def reduce_window(frames):
    """One state message from the frames of a publish window."""
    out = {}
    last = frames[-1]
    for key, v in last.items():
        if key in LAST or not isinstance(v, (int, float)):
            out[key] = v
            continue
        mean = sum(f[key] for f in frames) / len(frames)
        nd = DECIMALS.get(UNIT.get(key), 1)
        out[key] = round(mean, nd) if nd else round(mean)
    pv = [f["pv_total_power"] for f in frames]
    out["pv_power_min"], out["pv_power_max"] = min(pv), max(pv)
    out["samples"] = len(frames)
    return out


def rolling_stats(frames, attempts):
    """The 5 min view. `frames` and `attempts` are already trimmed to ROLLING."""
    out = {}
    if frames:
        fs = [f for _t, f in frames]
        out["pv_power_5m"] = round(sum(f["pv_total_power"] for f in fs) / len(fs))
        out["mode_changes_5m"] = sum(a["machine_state"] != b["machine_state"]
                                     for a, b in zip(fs, fs[1:]))
        bv = [f["battery_voltage"] for f in fs]
        out["battery_voltage_swing_5m"] = round(max(bv) - min(bv), 1)
        day = [f for f in fs if f["pv1_voltage"] >= PV_DAYLIGHT_V]
        out["pv_idle_pct_5m"] = (round(100 * sum(f["pv1_current"] <= PV_IDLE_A for f in day) / len(day))
                                 if day else 0)
    if attempts:
        out["link_ok_pct_5m"] = round(100 * sum(ok for _t, ok in attempts) / len(attempts))
    return out


def run(dry_run=False):
    lock = None if dry_run else D.acquire_singleton_lock()  # noqa: F841 (held for process lifetime)
    client = None if dry_run else D.make_client()
    stop = {"v": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(v=True))
    signal.signal(signal.SIGINT, lambda *_: stop.update(v=True))

    link = Link()
    window = []          # frames since the last publish
    frames = deque()     # (monotonic, frame) over ROLLING
    attempts = deque()   # (monotonic, ok) over ROLLING
    energy, energy_due = {}, 0.0
    publish_due = time.monotonic() + PUBLISH_INTERVAL
    config_due = time.monotonic() + PUBLISH_INTERVAL  # first snapshot after the first publish
    CONFIG_RETRY = 300

    while not stop["v"]:
        t = time.monotonic()

        f = link.frame()
        attempts.append((t, f is not None))
        if f:
            window.append(f)
            frames.append((t, f))
        while frames and frames[0][0] < t - ROLLING: frames.popleft()
        while attempts and attempts[0][0] < t - ROLLING: attempts.popleft()

        if f and t >= energy_due:
            e = link.energy()
            if e:
                energy, energy_due = e, t + ENERGY_INTERVAL
            else:
                energy_due = t + 5

        if time.monotonic() >= publish_due:
            publish_due = max(publish_due + PUBLISH_INTERVAL, time.monotonic())
            if window and energy:
                state = reduce_window(window)
                state.update(rolling_stats(frames, attempts))
                state.update(energy)
                payload = json.dumps(state)
                if dry_run:
                    print(payload)
                else:
                    client.publish(D.STATE_TOPIC, payload, retain=False)
                    D.touch_heartbeat()
                    print(f"[pub] n={state['samples']} pv={state['pv_total_power']}W "
                          f"({state['pv_power_min']}..{state['pv_power_max']}) "
                          f"5m={state.get('pv_power_5m')}W load={state['load_power']}W "
                          f"batV={state['battery_voltage']} link={state.get('link_ok_pct_5m')}%")
            else:
                print("[pub] skipped: no complete frame this window (stick busy or unreachable)",
                      file=sys.stderr)
            window = []

        # Setpoint snapshot: powmr_config_poll opens its own session and the stick
        # is happiest with one client, so ours is closed around it.
        reason = D.config_request["reason"]
        scheduled = config_due is not None and time.monotonic() >= config_due
        if (reason or scheduled) and not dry_run:
            D.config_request["reason"] = None
            link.close()
            ok = D.publish_config(client, reason or "scheduled")
            D.touch_heartbeat()  # the snapshot read (~20 s) eats into the healthcheck window
            window = []
            publish_due = time.monotonic() + PUBLISH_INTERVAL
            if scheduled:
                if ok:
                    config_due = time.monotonic() + D.CONFIG_INTERVAL if D.CONFIG_INTERVAL > 0 else None
                else:
                    config_due = time.monotonic() + CONFIG_RETRY

        pause = t + SAMPLE_INTERVAL - time.monotonic()
        if pause > 0:
            time.sleep(pause)

    link.close()
    if client:
        client.publish(D.AVAIL_TOPIC, "offline", retain=True)
        client.loop_stop(); client.disconnect()
    print("stopped")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print state payloads, no MQTT")
    a = ap.parse_args()
    if not P.IP or not P.SERIAL:
        sys.exit("INVERTER_IP and LOGGER_SERIAL must be set (env or powmr.env)")
    run(dry_run=a.dry_run)
