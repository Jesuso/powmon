import { test } from "node:test";
import assert from "node:assert/strict";
import { Store } from "./db.ts";
import { parseConfigSnapshot } from "./config.ts";
import type { ConfigSnapshot } from "../shared/types.ts";

const sp = (key: string, value: number) => ({ key, param: 4, reg: 0xe01b, name: key, raw: value * 10, value, unit: "V" });
const snap = (ts: number, value: number, reason = "scheduled"): ConfigSnapshot => ({
  ts, reason, setpoints: [sp("battery_to_mains_v", value), sp("float_v", 52.4)],
});

test("first snapshot logs each setpoint once, with no previous value", () => {
  const store = new Store(":memory:");
  assert.equal(store.saveConfig(snap(1000, 48)), 2);
  const { setpoints, history } = store.config();
  assert.equal(setpoints.length, 2);
  assert.deepEqual(history.map((h) => [h.key, h.old, h.new]).sort(), [
    ["battery_to_mains_v", null, 48], ["float_v", null, 52.4],
  ]);
});

test("an unchanged snapshot only moves the timestamp", () => {
  const store = new Store(":memory:");
  store.saveConfig(snap(1000, 48));
  assert.equal(store.saveConfig(snap(2000, 48)), 0);
  const { setpoints, history } = store.config();
  assert.deepEqual(setpoints.map((s) => s.ts), [2000, 2000]);
  assert.equal(history.length, 2); // only the two first sightings
});

test("a changed value is logged once, with old, new and the reason", () => {
  const store = new Store(":memory:");
  store.saveConfig(snap(1000, 48));
  assert.equal(store.saveConfig(snap(2000, 50, "write")), 1);
  assert.equal(store.saveConfig(snap(2000, 50, "write")), 0); // replayed retained message
  const { setpoints, history } = store.config();
  assert.equal(setpoints.find((s) => s.key === "battery_to_mains_v")?.value, 50);
  assert.deepEqual(history.filter((h) => h.old !== null),
    [{ ts: 2000, key: "battery_to_mains_v", old: 48, new: 50, source: "write" }]);
});

test("a snapshot older than the stored one is ignored", () => {
  const store = new Store(":memory:");
  store.saveConfig(snap(2000, 50));
  assert.equal(store.saveConfig(snap(1000, 48)), 0);
  const { setpoints, history } = store.config();
  assert.equal(setpoints.find((s) => s.key === "battery_to_mains_v")?.value, 50);
  assert.equal(history.length, 2); // the first sightings; the stale snapshot added none
});

const T = Date.UTC(2026, 0, 1);

test("parseConfigSnapshot accepts the collector payload", () => {
  const parsed = parseConfigSnapshot(JSON.stringify(snap(T, 48, "manual")));
  assert.deepEqual(parsed, snap(T, 48, "manual"));
});

test("parseConfigSnapshot rejects malformed payloads and drops bad setpoints", () => {
  assert.equal(parseConfigSnapshot("not json"), null);
  assert.equal(parseConfigSnapshot(JSON.stringify({ ts: T, setpoints: [] })), null);
  assert.equal(parseConfigSnapshot(JSON.stringify({ ts: "x", setpoints: [sp("a", 1)] })), null);
  assert.equal(parseConfigSnapshot(JSON.stringify({ ts: 1, setpoints: [sp("a", 1)] })), null);
  assert.equal(parseConfigSnapshot(JSON.stringify({ ts: T + 0.5, setpoints: [sp("a", 1)] })), null);
  const mixed = parseConfigSnapshot(JSON.stringify({
    ts: T,
    setpoints: [
      sp("ok_key", 1), { ...sp("bad key!", 1) }, { ...sp("nan", 1), value: "12" },
      { ...sp("frac_reg", 1), reg: 1.5 }, sp("ok_key", 2),
    ],
  }));
  assert.deepEqual(mixed?.setpoints.map((s) => s.key), ["ok_key"]);
  assert.equal(mixed?.reason, "snapshot");
});

test("a partial snapshot leaves the other setpoints' timestamps alone", () => {
  const store = new Store(":memory:");
  store.saveConfig(snap(1000, 48));
  store.saveConfig({ ts: 2000, reason: "manual", setpoints: [sp("float_v", 52.4)] });
  const ts = Object.fromEntries(store.config().setpoints.map((s) => [s.key, s.ts]));
  assert.deepEqual(ts, { battery_to_mains_v: 1000, float_v: 2000 });
});
