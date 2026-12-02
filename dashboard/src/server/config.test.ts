import { test } from "node:test";
import assert from "node:assert/strict";
import { Store } from "./db.ts";
import { parseConfigSnapshot } from "./config.ts";
import type { ConfigSnapshot } from "../shared/types.ts";

const sp = (key: string, value: number) => ({ key, param: 4, reg: 0xe01b, name: key, raw: value * 10, value, unit: "V" });
const snap = (ts: number, value: number, reason = "scheduled"): ConfigSnapshot => ({
  ts, reason, setpoints: [sp("battery_to_mains_v", value), sp("float_v", 52.4)],
});

test("first snapshot stores the setpoints without logging changes", () => {
  const store = new Store(":memory:");
  assert.equal(store.saveConfig(snap(1000, 48)), 0);
  const { setpoints, history } = store.config();
  assert.equal(setpoints.length, 2);
  assert.equal(history.length, 0);
});

test("an unchanged snapshot only moves the timestamp", () => {
  const store = new Store(":memory:");
  store.saveConfig(snap(1000, 48));
  assert.equal(store.saveConfig(snap(2000, 48)), 0);
  const { setpoints, history } = store.config();
  assert.deepEqual(setpoints.map((s) => s.ts), [2000, 2000]);
  assert.equal(history.length, 0);
});

test("a changed value is logged once, with old, new and the reason", () => {
  const store = new Store(":memory:");
  store.saveConfig(snap(1000, 48));
  assert.equal(store.saveConfig(snap(2000, 50, "write")), 1);
  assert.equal(store.saveConfig(snap(2000, 50, "write")), 0); // replayed retained message
  const { setpoints, history } = store.config();
  assert.equal(setpoints.find((s) => s.key === "battery_to_mains_v")?.value, 50);
  assert.deepEqual(history, [{ ts: 2000, key: "battery_to_mains_v", old: 48, new: 50, source: "write" }]);
});

test("a snapshot older than the stored one is ignored", () => {
  const store = new Store(":memory:");
  store.saveConfig(snap(2000, 50));
  assert.equal(store.saveConfig(snap(1000, 48)), 0);
  const { setpoints, history } = store.config();
  assert.equal(setpoints.find((s) => s.key === "battery_to_mains_v")?.value, 50);
  assert.equal(history.length, 0);
});

test("parseConfigSnapshot accepts the collector payload", () => {
  const now = 5000;
  const parsed = parseConfigSnapshot(JSON.stringify(snap(1000, 48, "manual")), now);
  assert.deepEqual(parsed, snap(1000, 48, "manual"));
});

test("parseConfigSnapshot rejects malformed payloads and drops bad setpoints", () => {
  const now = 5000;
  assert.equal(parseConfigSnapshot("not json", now), null);
  assert.equal(parseConfigSnapshot(JSON.stringify({ ts: 1000, setpoints: [] }), now), null);
  assert.equal(parseConfigSnapshot(JSON.stringify({ ts: "x", setpoints: [sp("a", 1)] }), now), null);
  assert.equal(parseConfigSnapshot(JSON.stringify({ ts: now + 2 * 86400_000, setpoints: [sp("a", 1)] }), now), null);
  const mixed = parseConfigSnapshot(JSON.stringify({
    ts: 1000,
    setpoints: [sp("ok_key", 1), { ...sp("bad key!", 1) }, { ...sp("nan", 1), value: "12" }, sp("ok_key", 2)],
  }), now);
  assert.deepEqual(mixed?.setpoints.map((s) => s.key), ["ok_key"]);
  assert.equal(mixed?.reason, "snapshot");
});
