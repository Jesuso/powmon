# Changelog

All notable changes to PowMon are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Battery chart: volts on the left axis, SOC on the right (fixed 0–100 %).
  New reference lines for battery recharge [37], over-discharge [12] and
  discharge limit [15]. The [04]/[05] switch lines are hidden when the output
  priority is AC1ST or MIXLOD, where they have no effect.
- `powmr_config_set.py` writes [07], [10], [13], [28], [57], [78] and the
  sectional time windows [40]–[45] / [47]–[52] (`HH:MM`), with the ranges and
  steps the V2.31.07 LCD allows. The setpoint snapshot adds [08], [13] and [78].
  V2.31.07 register mapping documented in `docs/srne_config_registers.md`.

- **Inverter setpoints refresh themselves.** The collector reads the config
  registers at start, every `CONFIG_INTERVAL` (default 24 h) and whenever
  something publishes to `<BASE_TOPIC>/config/refresh`, and publishes the
  snapshot on `<BASE_TOPIC>/config`; the dashboard stores it. The Refresh
  button now asks for a real read (`POST /api/config/refresh`, 30 s cooldown)
  instead of re-reading the stored snapshot. The panel's "updated" age is that
  of the oldest setpoint, so a partial read cannot make stale values look fresh.
- `collector/powmr_config_set.py`: changes a small whitelist of inverter
  setpoints, dry run by default. Checks range, step and threshold ordering,
  orders the writes so no intermediate state is invalid, reads everything back,
  and asks the daemon for a fresh snapshot. Covers the under-voltage alarm [14]
  too, and the boost [09], float [11] and equalize [17] voltages, with boost as
  the ceiling of the three and the floors fw V2.31.07 accepts (boost and
  equalize 54.0 V, float 52.8 V). The boost ≥ [05] rule only applies in
  PV1ST/BT1ST, where [05] acts. Included in the collector image, so
  it can be run with `docker compose exec collector`.
- Optional **`SETTINGS_PASSWORD`** gate on settings writes. Unset → no gate
  (unchanged). When set, `PUT /api/settings` requires a session minted by
  `POST /api/auth` (constant-time password check, httpOnly signed cookie). For
  public exposure; see `docs/exposure.md`.
- Container healthchecks for all three services so `docker compose ps` reports
  real status: dashboard probes `/api/health`, mosquitto does a test publish, and
  the collector checks a poll heartbeat. Dependents now wait for the broker to be
  healthy before starting (`depends_on: condition: service_healthy`).

### Fixed

- Config register reads no longer report a valid address as `illegal` after a
  single lost frame while the daemon is polling the same logger.
- Setpoints panel no longer goes stale under Docker, where nothing ran
  `powmr_config_poll.py --save` and the collector could not reach the
  dashboard's database.
- The setpoint change log gets a row only when a value changes or is first seen;
  a refresh of unchanged values adds nothing.
- Collector logs are no longer invisible: `PYTHONUNBUFFERED=1` makes `print()`
  flush immediately, so `docker compose logs collector` shows samples live
  instead of looking dead while the daemon polls fine.

## [0.1.0] — 2026-06-13

First public release.

### Added

- **Collector** (`collector/`) — Python daemon polling a PowMr / SRNE hybrid
  inverter over Solarman V5 / Modbus (TCP 8899), publishing telemetry and Home
  Assistant MQTT auto-discovery under the `solar/inverter/#` topic contract.
- **Dashboard** (`dashboard/`) — TypeScript / Fastify + SQLite app: live state
  over SSE, 30 days of history over REST, spent-vs-saved money view, day-compare,
  battery SOC/voltage with real setpoints. Light / dark / OS themes, English /
  Spanish, phone-to-wall-tablet responsive.
- **Mosquitto** config for the bundled Docker stack.
- One-command Docker stack (`compose.yml`) plus bare-metal / systemd units.
- **Home Assistant** integration via MQTT discovery.
- Optional public exposure via Cloudflare Tunnel (`infra/`, OpenTofu).
- Documented SRNE config + telemetry register maps (`docs/`), with third-party
  attribution in `SOURCES.md`.
- Project kit: README, CONTRIBUTING, Code of Conduct, Security Policy, issue /
  PR templates, and CI (dashboard build, collector compile, compose validation,
  gitleaks secret scan).

### Security

- Read-only by design — no code path writes to the inverter.
- Local-first — no cloud account; nothing leaves the LAN unless public exposure
  is explicitly opted into.

[Unreleased]: https://github.com/Jesuso/powmon/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/Jesuso/powmon/releases/tag/v0.1.0
