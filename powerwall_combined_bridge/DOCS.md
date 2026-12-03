# Powerwall Combined Bridge

This add-on exposes a single JSON endpoint that combines:

- House A Tesla Powerwall data via direct signed `v1r`
- House B Tesla Powerwall data via direct signed `v1r`
- An optional Shelly Gen2/Gen3 Energy Meter on the grid side

The endpoint is served on:

- `http://homeassistant.local:8676/status`

## What you need

1. A verified RSA private key for direct Powerwall `v1r` access.
2. The correct host and DIN mapping for each Powerwall.
3. Optionally, the Shelly meter base URL and credentials.

## RSA key placement

`/config` is an internal container path, not something you browse directly in the Home Assistant UI.

This add-on maps the Home Assistant add-on config folder into the container as `/config`.

If you want to provide the key as a file, place your verified private key in the add-on config folder on the Home Assistant host and keep the default option `rsa_key_path: /config/tedapi_rsa_private.pem`.

For GitHub-installed add-ons, the host-side folder is:

- `/addon_configs/<repository_id>_powerwall_combined_bridge/`

For local add-ons, the host-side folder is:

- `/addon_configs/local_powerwall_combined_bridge/tedapi_rsa_private.pem`

Inside the add-on container, this is available at:

- `/config/tedapi_rsa_private.pem`

The default option `rsa_key_path` already points there.

If you do not want to manage a host-side file, you can instead paste the base64-encoded private key into the add-on option `rsa_private_key_base64`. The add-on will decode it into its persistent `/data` volume automatically at startup and use that copy instead.

## Default Powerwall mapping

- House A: `192.168.1.68` with DIN `1707000-30-K--TG124347001PEX`
- House B: `192.168.1.59` with DIN `1707000-30-K--TG1243480014GF`

## Shelly meter

If you enable the Shelly section, the add-on will call:

- `Shelly.GetDeviceInfo`
- `EM.GetStatus?id=0`

The combined `totals.grid_w` value will then come from the Shelly `total_act_power` field instead of the Powerwall site sum.

## Home Assistant integration

This add-on now ships with a native Home Assistant custom integration payload and installs it into Home Assistant's `custom_components` directory automatically on add-on startup.

That means you do not need to manually copy integration files into HAOS.

If the bundled integration files changed, the add-on restarts Home Assistant Core automatically so it can load the updated custom component.

After that, the add-on attempts to create the `Powerwall Combined Bridge` integration entry automatically.

Then in Home Assistant:

1. Open Devices & Services.
2. Confirm `Powerwall Combined Bridge` exists as an integration entry.
3. If it was not created automatically, add it manually and enter the bridge URL, usually `http://homeassistant.local:8676/status` or your HA host IP on port `8676`.

If you only see CPU and memory entities, those are Supervisor add-on diagnostics. The actual Powerwall entities come from the bundled custom integration entry, not from the add-on device card itself.

The older YAML path is still available if you want it. The example package remains in:

- `home_assistant_rest_package.yaml`

Point `resource:` to your HA host IP or `homeassistant.local` on port `8676`.

## Powerwall control services

The integration exposes write controls as Home Assistant services (actions), not entities. Find them in Developer Tools > Actions by searching `powerwall_combined_bridge`:

- `powerwall_combined_bridge.set_mode` — set operating mode (`self_consumption`, `autonomous`, `backup`).
- `powerwall_combined_bridge.set_operation` — set `mode` and/or `reserve_percent` in one call.
- `powerwall_combined_bridge.set_reserve` — set backup reserve percent (Tesla-app scale).
- `powerwall_combined_bridge.dispatch_power` — request a timed battery charge/discharge setpoint.
- `powerwall_combined_bridge.resume_operation` — end an active dispatch and return to the configured mode.

Common fields:

- `site` — a configured site key (for example `house_a`); omit to apply to all Powerwalls.
- `entry_id` — only needed if more than one integration entry exists.

Each service returns the gateway response. Use `response_variable` to capture it, for example:

```yaml
action: powerwall_combined_bridge.dispatch_power
data:
  power_watts: 2000
  duration_seconds: 120
response_variable: pw
```

The response includes the gateway acknowledgement (`result`) and post-command telemetry (`current_power_w`, `default_real_mode`, `backup_reserve_percent`) per site.

### Control write path

Mode and reserve changes are config writes over the signed `v1r` transport (`write_config_v1r`), using keys `default_real_mode` and `site_info.backup_reserve_percent` (reserve is converted from Tesla-app scale to gateway raw scale as `raw = app * 0.95 + 5`). These are reliable and are the recommended way to steer battery behaviour (for example a time-of-use mode schedule).

## Battery dispatch findings

`dispatch_power` maps to Tesla's undocumented local battery dispatch command (`dispatch_battery_power`). It is confirmed working on this PW3 setup: a single command with an explicit `duration_seconds` (tested at 120 seconds) produces real charge/discharge at the requested wattage, and the Powerwall returns to its configured mode when the session ends. Notes:

- The command requires the add-on's bundled `pypowerwall` to expose `TEDAPIv1r.dispatch_battery_power` (pinned to `pypowerwall==0.25.0`). Older pins such as `0.17.1` have `write_config_v1r` (so `set_mode` / `set_reserve` work) but not the dispatch methods, and the service returns a clear "upgrade the add-on" error instead.
- An acknowledgement confirms acceptance, not measured power. Check the `Battery Power` reading to observe the real result.
- Positive `power_watts` discharges; negative charges; zero holds. Call `resume_operation` to end a session early.
- Firmware applies its own limits. Some PW3 firmware rejects discharge requests above roughly 10 kW, and reports rejections with status codes (11 = requested wattage above an allowed limit, with a usable maximum; 12 = not supported by firmware).
- Physical constraints still apply: a charge request cannot move a full battery, and needs an available charge source (solar surplus or grid charging).

For longer sessions, the gateway may enforce its own internal dispatch lease, in which case a long single command could expire before the requested duration ends; renewing the dispatch periodically (see https://github.com/HarrisonC/powerwall-force-ha and its `docs/protocol.md`) would extend it. Short sessions (around 2 minutes) work directly here without renewal. For always-on scheduling of battery behaviour, prefer `set_mode` / `set_reserve`, which write config directly.

Dispatch requires the add-on's bundled `pypowerwall` to expose `TEDAPIv1r.dispatch_battery_power` (pinned to `pypowerwall==0.25.0`).