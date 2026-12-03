#!/usr/bin/env python3

from __future__ import annotations

import argparse
import html
import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from powerwall_v1r_direct import fetch_artifact, make_seeded_client
from pypowerwall.tedapi.tedapi_v1r import TEDAPIv1r


DEFAULT_CONFIG_PATH = "bridge_config.json"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Combine direct Powerwall v1r data with an optional Shelly EM meter for Home Assistant.",
    )
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="Path to bridge configuration JSON")
    parser.add_argument("--once", action="store_true", help="Print a single snapshot JSON and exit")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host for serve mode")
    parser.add_argument("--port", type=int, default=8676, help="HTTP bind port for serve mode")
    parser.add_argument("--interval", type=int, default=15, help="Refresh interval in seconds for serve mode")
    return parser.parse_args()


def load_config(path: str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def build_url(base_url: str, method: str, params: dict[str, Any] | None = None) -> str:
    normalized = base_url.rstrip("/")
    url = f"{normalized}/rpc/{method}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return url


def build_shelly_opener(config: dict[str, Any]) -> urllib.request.OpenerDirector:
    handlers: list[Any] = []
    username = config.get("username")
    password = config.get("password")
    auth_type = (config.get("auth_type") or "").lower()
    if username and password and auth_type in {"basic", "digest"}:
        password_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        password_mgr.add_password(None, config["base_url"], username, password)
        if auth_type == "basic":
            handlers.append(urllib.request.HTTPBasicAuthHandler(password_mgr))
        else:
            handlers.append(urllib.request.HTTPDigestAuthHandler(password_mgr))
    return urllib.request.build_opener(*handlers)


def shelly_rpc(config: dict[str, Any], method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    opener = build_shelly_opener(config)
    request = urllib.request.Request(build_url(config["base_url"], method, params), method="GET")
    with opener.open(request, timeout=config.get("timeout", 10)) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_shelly_snapshot(config: dict[str, Any]) -> dict[str, Any]:
    em_id = int(config.get("em_id", 0))
    device = shelly_rpc(config, "Shelly.GetDeviceInfo")
    em_status = shelly_rpc(config, "EM.GetStatus", {"id": em_id})
    return {
        "device": device,
        "em": em_status,
        "summary": {
            "device_id": device.get("id"),
            "model": device.get("model"),
            "firmware_version": device.get("ver"),
            "total_current_a": em_status.get("total_current"),
            "total_active_power_w": em_status.get("total_act_power"),
            "total_apparent_power_va": em_status.get("total_aprt_power"),
            "phase_a": {
                "voltage_v": em_status.get("a_voltage"),
                "current_a": em_status.get("a_current"),
                "active_power_w": em_status.get("a_act_power"),
                "apparent_power_va": em_status.get("a_aprt_power"),
                "pf": em_status.get("a_pf"),
                "freq_hz": em_status.get("a_freq"),
            },
            "phase_b": {
                "voltage_v": em_status.get("b_voltage"),
                "current_a": em_status.get("b_current"),
                "active_power_w": em_status.get("b_act_power"),
                "apparent_power_va": em_status.get("b_aprt_power"),
                "pf": em_status.get("b_pf"),
                "freq_hz": em_status.get("b_freq"),
            },
            "phase_c": {
                "voltage_v": em_status.get("c_voltage"),
                "current_a": em_status.get("c_current"),
                "active_power_w": em_status.get("c_act_power"),
                "apparent_power_va": em_status.get("c_aprt_power"),
                "pf": em_status.get("c_pf"),
                "freq_hz": em_status.get("c_freq"),
            },
            "neutral_current_a": em_status.get("n_current"),
            "errors": em_status.get("errors", []),
        },
    }


def safe_number(value: Any) -> float:
    if value is None:
        return 0.0
    return float(value)


def current_power_map(site_summary: Any) -> dict[str, Any]:
    if not isinstance(site_summary, dict):
        return {}
    current_power = site_summary.get("current_power_w")
    if not isinstance(current_power, dict):
        return {}
    return current_power


def resolve_phase_site_map(config: dict[str, Any], sites: dict[str, Any]) -> dict[str, str]:
    resolved: dict[str, str] = {}
    remaining = set(sites.keys())

    configured = config.get("phase_site_map")
    if isinstance(configured, dict):
        for phase in ("phase_a", "phase_b", "phase_c"):
            site_key = configured.get(phase)
            if isinstance(site_key, str) and site_key in remaining:
                resolved[phase] = site_key
                remaining.remove(site_key)

    alias_map = {
        "phase_a": ("phase_a", "a", "house_a", "site_a"),
        "phase_b": ("phase_b", "b", "house_b", "site_b"),
        "phase_c": ("phase_c", "c", "house_c", "site_c"),
    }
    for phase, aliases in alias_map.items():
        if phase in resolved:
            continue
        for alias in aliases:
            if alias in remaining:
                resolved[phase] = alias
                remaining.remove(alias)
                break

    for phase in ("phase_a", "phase_b", "phase_c"):
        if phase in resolved:
            continue
        if not remaining:
            break
        next_site = sorted(remaining)[0]
        resolved[phase] = next_site
        remaining.remove(next_site)

    return resolved


def summary_error_message(site_config: dict[str, Any], summary: Any) -> str:
    key_path = site_config.get("rsa_key_path", "<unknown>")
    if not isinstance(summary, dict):
        return f"ValueError: summary response was empty; check RSA key at {key_path}"
    if not isinstance(summary.get("current_power_w"), dict):
        if summary.get("site_name") is None and not summary.get("firmware_version"):
            return (
                "ValueError: current_power_w was unavailable; likely wrong or unverified RSA key "
                f"at {key_path}"
            )
        return "ValueError: current_power_w was unavailable; this site contributes 0 W to totals"
    return ""


def _site_password(site_config: dict[str, Any]) -> str:
    return site_config.get("password") or "unused-direct-v1r"


def make_site_clients(site_config: dict[str, Any]) -> tuple[Any, TEDAPIv1r]:
    password = _site_password(site_config)
    rsa_key_path = site_config.get("rsa_key_path", ".pypowerwall-auth/tedapi_rsa_private.pem")
    transport = TEDAPIv1r(
        host=site_config["host"],
        password=password,
        rsa_key_path=rsa_key_path,
        timeout=int(site_config.get("timeout", 10)),
    )
    summary_client = make_seeded_client(
        site_config["host"],
        site_config["din"],
        rsa_key_path,
        password,
    )
    return summary_client, transport


def _as_finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _as_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if number <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return number


def _scale_reserve_to_raw(app_percent: float) -> float:
    # Tesla app scale (what the user sees) -> gateway raw scale.
    return app_percent * 0.95 + 5.0


def _run_control_action(transport: TEDAPIv1r, din: str, action: str, payload: dict[str, Any]) -> Any:
    if action == "set_mode":
        mode = payload.get("mode")
        if not isinstance(mode, str) or not mode:
            raise ValueError("mode must be a non-empty string")
        if not transport.write_config_v1r(din, {"default_real_mode": mode}):
            raise RuntimeError("Gateway rejected mode change")
        return {"set_mode": {"real_mode": mode}}
    if action == "set_operation":
        mode = payload.get("mode")
        reserve = payload.get("reserve_percent")
        if mode is None and reserve is None:
            raise ValueError("set_operation requires mode and/or reserve_percent")
        mode_value = mode if isinstance(mode, str) and mode else None
        if mode is not None and mode_value is None:
            raise ValueError("mode must be a non-empty string")
        updates: dict[str, Any] = {}
        if mode_value is not None:
            updates["default_real_mode"] = mode_value
        if reserve is not None:
            updates["site_info.backup_reserve_percent"] = _scale_reserve_to_raw(
                _as_finite_float("reserve_percent", reserve)
            )
        if not transport.write_config_v1r(din, updates):
            raise RuntimeError("Gateway rejected operation change")
        return {"set_operation": updates}
    if action == "set_reserve":
        updates = {
            "site_info.backup_reserve_percent": _scale_reserve_to_raw(
                _as_finite_float("reserve_percent", payload.get("reserve_percent"))
            )
        }
        if not transport.write_config_v1r(din, updates):
            raise RuntimeError("Gateway rejected reserve change")
        return {"set_reserve": updates}
    if action == "dispatch_power":
        power_watts = _as_finite_float("power_watts", payload.get("power_watts"))
        duration_seconds = _as_positive_int("duration_seconds", payload.get("duration_seconds"))
        dispatch = getattr(transport, "dispatch_battery_power", None)
        if dispatch is None:
            raise RuntimeError(
                "dispatch_power needs pypowerwall with TEDAPIv1r.dispatch_battery_power; upgrade the add-on"
            )
        result = dispatch(din, power_watts, duration_seconds)
        if result is None:
            raise RuntimeError("Gateway did not acknowledge dispatch_power")
        return result
    if action == "resume_operation":
        resume = getattr(transport, "resume_battery_operation", None)
        if resume is None:
            raise RuntimeError(
                "resume_operation needs pypowerwall with TEDAPIv1r.resume_battery_operation; upgrade the add-on"
            )
        result = resume(din)
        if result is None:
            raise RuntimeError("Gateway did not acknowledge resume_operation")
        return result
    raise ValueError(f"Unsupported control action: {action}")


def execute_site_action(site_name: str, site_config: dict[str, Any], action: str, payload: dict[str, Any]) -> dict[str, Any]:
    summary_client, transport = make_site_clients(site_config)
    din = site_config["din"]

    result = _run_control_action(transport, din, action, payload)

    summary = fetch_artifact(summary_client, transport, "summary", din)
    response: dict[str, Any] = {
        "site": site_name,
        "action": action,
        "result": result,
    }
    if isinstance(summary, dict):
        response["current_power_w"] = summary.get("current_power_w")
        response["default_real_mode"] = summary.get("default_real_mode")
        response["backup_reserve_percent"] = summary.get("backup_reserve_percent")
    return response


def execute_control(config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    action = payload.get("action")
    if not isinstance(action, str) or not action:
        raise ValueError("action must be a non-empty string")

    powerwalls = config.get("powerwalls")
    if not isinstance(powerwalls, dict) or not powerwalls:
        raise ValueError("No configured powerwalls")

    site = payload.get("site")
    if site is None or site == "all":
        target_sites = sorted(powerwalls.keys())
    elif isinstance(site, str) and site in powerwalls:
        target_sites = [site]
    else:
        raise ValueError("site must be 'all' or a configured site key")

    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for site_name in target_sites:
        try:
            results[site_name] = execute_site_action(site_name, powerwalls[site_name], action, payload)
        except Exception as exc:
            errors[site_name] = f"{type(exc).__name__}: {exc}"

    return {
        "ok": not errors,
        "action": action,
        "site": site if site is not None else "all",
        "results": results,
        "errors": errors,
    }


def combine_snapshot(config: dict[str, Any]) -> dict[str, Any]:
    sites: dict[str, Any] = {}
    errors: dict[str, str] = {}

    for site_name, site_config in config.get("powerwalls", {}).items():
        try:
            password = site_config.get("password") or "unused-direct-v1r"
            transport = TEDAPIv1r(
                host=site_config["host"],
                password=password,
                rsa_key_path=site_config.get("rsa_key_path", ".pypowerwall-auth/tedapi_rsa_private.pem"),
                timeout=int(site_config.get("timeout", 10)),
            )
            client = make_seeded_client(
                site_config["host"],
                site_config["din"],
                site_config.get("rsa_key_path", ".pypowerwall-auth/tedapi_rsa_private.pem"),
                password,
            )
            summary = fetch_artifact(client, transport, "summary", site_config["din"])
            sites[site_name] = summary
            issue = summary_error_message(site_config, summary)
            if issue:
                errors[site_name] = issue
        except Exception as exc:
            errors[site_name] = f"{type(exc).__name__}: {exc}"

    shelly = None
    shelly_summary = None
    if config.get("shelly", {}).get("enabled"):
        try:
            shelly = fetch_shelly_snapshot(config["shelly"])
            shelly_summary = shelly["summary"]
        except Exception as exc:
            errors["shelly"] = f"{type(exc).__name__}: {exc}"

    house_power_values = [current_power_map(item) for item in sites.values()]
    total_solar = sum(safe_number(item.get("SOLAR")) for item in house_power_values)
    total_home = sum(safe_number(item.get("LOAD")) for item in house_power_values)
    total_battery = sum(safe_number(item.get("BATTERY")) for item in house_power_values)
    total_site_sum = sum(safe_number(item.get("SITE")) for item in house_power_values)
    phase_site_map = resolve_phase_site_map(config, sites)

    def phase_load_w(phase_key: str) -> float | None:
        site_key = phase_site_map.get(phase_key)
        if site_key is None:
            return None
        return safe_number(current_power_map(sites.get(site_key)).get("LOAD"))

    grid_w = shelly_summary.get("total_active_power_w") if shelly_summary else total_site_sum
    grid_source = "shelly_em" if shelly_summary else "powerwall_site_sum"

    totals = {
        "solar_w": total_solar,
        "home_w": total_home,
        "battery_w": total_battery,
        "phase_a_w": phase_load_w("phase_a"),
        "phase_b_w": phase_load_w("phase_b"),
        "phase_c_w": phase_load_w("phase_c"),
        "grid_w": grid_w,
        "grid_source": grid_source,
        "phase_site_map": phase_site_map,
        "powerwall_site_sum_w": total_site_sum,
        "balance_w": total_solar + total_battery + safe_number(grid_w) - total_home,
    }

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "sites": sites,
        "shelly": shelly,
        "totals": totals,
        "errors": errors,
    }


def format_metric(value: Any, unit: str = "") -> str:
        if value is None:
                return "Unavailable"
        if isinstance(value, float):
                text = f"{value:.1f}" if not value.is_integer() else f"{int(value)}"
        else:
                text = str(value)
        return f"{text} {unit}".strip()


def build_status_page(snapshot: dict[str, Any]) -> str:
        totals = snapshot.get("totals") or {}
        sites = snapshot.get("sites") or {}
        errors = snapshot.get("errors") or {}
        cards = [
                ("Solar", format_metric(totals.get("solar_w"), "W")),
                ("Home", format_metric(totals.get("home_w"), "W")),
                ("Battery", format_metric(totals.get("battery_w"), "W")),
                ("Grid", format_metric(totals.get("grid_w"), "W")),
                ("Grid Source", format_metric(totals.get("grid_source"))),
                ("Updated", format_metric(snapshot.get("generated_at"))),
        ]
        card_html = "".join(
                f"<section class='card'><h2>{html.escape(label)}</h2><p>{html.escape(value)}</p></section>" for label, value in cards
        )

        rows = []
        for site_key, site in sites.items():
                site = site or {}
                current = site.get("current_power_w") or {}
                rows.append(
                        "<tr>"
                        f"<td>{html.escape(site.get('site_name') or site_key)}</td>"
                        f"<td>{html.escape(format_metric(current.get('SOLAR'), 'W'))}</td>"
                        f"<td>{html.escape(format_metric(current.get('LOAD'), 'W'))}</td>"
                        f"<td>{html.escape(format_metric(current.get('BATTERY'), 'W'))}</td>"
                        f"<td>{html.escape(format_metric(site.get('battery_level_percent'), '%'))}</td>"
                        f"<td>{html.escape(format_metric(site.get('grid_status')))}</td>"
                        "</tr>"
                )
        rows_html = "".join(rows) or "<tr><td colspan='6'>No site data available</td></tr>"

        error_items = "".join(
                f"<li><strong>{html.escape(name)}:</strong> {html.escape(message)}</li>" for name, message in errors.items()
        )
        errors_html = f"<ul>{error_items}</ul>" if error_items else "<p>No active bridge errors.</p>"

        return f"""<!DOCTYPE html>
<html lang='en'>
<head>
    <meta charset='utf-8'>
    <meta name='viewport' content='width=device-width, initial-scale=1'>
    <title>Powerwall Combined Bridge</title>
    <style>
        :root {{ color-scheme: light; --bg:#f4f7f8; --card:#ffffff; --text:#0f1720; --muted:#4f6473; --border:#d8e1e8; }}
        body {{ margin:0; font-family: ui-sans-serif, system-ui, sans-serif; background:linear-gradient(180deg, #eef6f8, var(--bg)); color:var(--text); }}
        main {{ max-width: 1100px; margin: 0 auto; padding: 24px; }}
        h1 {{ margin-bottom: 6px; }}
        p.meta {{ color: var(--muted); margin-top: 0; }}
        .cards {{ display:grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 16px; margin: 24px 0; }}
        .card, .panel {{ background: var(--card); border: 1px solid var(--border); border-radius: 16px; padding: 18px; box-shadow: 0 10px 30px rgba(15, 23, 32, 0.06); }}
        .card h2 {{ font-size: 0.95rem; color: var(--muted); margin: 0 0 8px; }}
        .card p {{ font-size: 1.45rem; font-weight: 700; margin: 0; }}
        .layout {{ display:grid; grid-template-columns: 2fr 1fr; gap: 16px; }}
        table {{ width:100%; border-collapse: collapse; }}
        th, td {{ text-align:left; padding: 10px 8px; border-bottom: 1px solid var(--border); }}
        th {{ color: var(--muted); font-weight: 600; }}
        code {{ background:#eef3f5; padding:2px 6px; border-radius:6px; }}
        @media (max-width: 800px) {{ .layout {{ grid-template-columns: 1fr; }} main {{ padding: 16px; }} }}
    </style>
</head>
<body>
    <main>
        <h1>Powerwall Combined Bridge</h1>
        <p class='meta'>JSON API at <code>/status</code>. Health endpoint at <code>/health</code>.</p>
        <section class='cards'>{card_html}</section>
        <section class='layout'>
            <section class='panel'>
                <h2>Sites</h2>
                <table>
                    <thead>
                        <tr><th>Site</th><th>Solar</th><th>Load</th><th>Battery</th><th>Charge</th><th>Grid</th></tr>
                    </thead>
                    <tbody>{rows_html}</tbody>
                </table>
            </section>
            <section class='panel'>
                <h2>Errors</h2>
                {errors_html}
            </section>
        </section>
    </main>
</body>
</html>
"""


@dataclass
class SnapshotStore:
    config: dict[str, Any]
    interval: int
    snapshot: dict[str, Any] | None = None
    lock: threading.Lock = threading.Lock()

    def refresh(self) -> None:
        latest = combine_snapshot(self.config)
        with self.lock:
            self.snapshot = latest

    def get_snapshot(self) -> dict[str, Any]:
        with self.lock:
            if self.snapshot is None:
                self.snapshot = combine_snapshot(self.config)
            return self.snapshot

    def run(self) -> None:
        while True:
            try:
                self.refresh()
            except Exception:
                pass
            time.sleep(self.interval)


def make_handler(store: SnapshotStore):
    class Handler(BaseHTTPRequestHandler):
        def _write_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path not in {"/", "/status", "/health"}:
                self.send_response(404)
                self.end_headers()
                return
            payload = store.get_snapshot()
            if self.path == "/":
                body = build_status_page(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/health":
                body = json.dumps(
                    {
                        "status": "ok",
                        "generated_at": payload.get("generated_at"),
                        "error_count": len(payload.get("errors") or {}),
                    },
                    indent=2,
                ).encode("utf-8")
            else:
                body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            if self.path != "/control":
                self.send_response(404)
                self.end_headers()
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                payload = json.loads(raw_body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Request body must be a JSON object")
                result = execute_control(store.config, payload)
                store.refresh()
            except ValueError as exc:
                self._write_json(400, {"ok": False, "error": str(exc)})
                return
            except Exception as exc:
                self._write_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                return

            status = 200 if result.get("ok") else 207
            self._write_json(status, result)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return Handler


def main() -> int:
    args = parse_args()
    config = load_config(args.config)

    if args.once:
        print(json.dumps(combine_snapshot(config), indent=2))
        return 0

    store = SnapshotStore(config=config, interval=args.interval)
    store.refresh()
    thread = threading.Thread(target=store.run, daemon=True)
    thread.start()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(store))
    print(f"Serving combined energy snapshot on http://{args.host}:{args.port}/status")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())