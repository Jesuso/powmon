import type { ConfigSnapshot } from "../shared/types.ts";

const isNum = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const isInt = (v: unknown): v is number => Number.isInteger(v);
const MIN_TS = Date.UTC(2020, 0, 1); // anything earlier is not an epoch-ms timestamp

// Validate a <BASE>/config MQTT payload. Returns null for anything malformed so a
// bad message can never reach the database. Setpoints that fail validation are
// dropped individually; a snapshot with none left is rejected.
// The caller decides which clock to trust for `ts` (see the MQTT handler).
export function parseConfigSnapshot(payload: string): ConfigSnapshot | null {
  let o: unknown;
  try { o = JSON.parse(payload); } catch { return null; }
  if (!o || typeof o !== "object") return null;
  const { ts, reason, setpoints } = o as Record<string, unknown>;
  if (!isInt(ts) || ts < MIN_TS) return null;
  if (!Array.isArray(setpoints)) return null;
  const clean: ConfigSnapshot["setpoints"] = [];
  const seen = new Set<string>();
  for (const s of setpoints as Record<string, unknown>[]) {
    if (!s || typeof s !== "object") continue;
    const { key, param, reg, name, raw, value, unit } = s;
    if (typeof key !== "string" || !/^[a-z0-9_]{1,40}$/.test(key) || seen.has(key)) continue;
    if (!isInt(param) || !isInt(reg) || !isInt(raw) || !isNum(value)) continue;
    seen.add(key);
    clean.push({
      key, param, reg, raw, value,
      name: typeof name === "string" ? name.slice(0, 80) : key,
      unit: typeof unit === "string" ? unit.slice(0, 8) : "",
    });
  }
  if (!clean.length) return null;
  return {
    ts,
    reason: typeof reason === "string" && reason ? reason.slice(0, 32) : "snapshot",
    setpoints: clean,
  };
}
