"""Tests for weatherstation.web HTTP server and deploy/update-portal-index.sh."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import stat
import subprocess
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from weatherstation.alerts import AlertThresholds
from weatherstation.config import load_config
from weatherstation.web import MAX_BODY_BYTES, WebContext, create_server


def _start_server(
    env_file: Path,
    *,
    config_path: Path | None = None,
    triggers: list[str] | None = None,
    trigger_result: tuple[bool, str] = (True, ""),
):
    calls = triggers if triggers is not None else []

    def _trigger() -> tuple[bool, str]:
        calls.append("collect")
        return trigger_result

    ctx = WebContext(
        env_file=env_file,
        config_path=config_path,
        collect_service="weatherstation-collect.service",
        collect_timer="weatherstation-collect.timer",
        trigger_fn=_trigger,
        service_status_fn=lambda: {
            "service_name": "weatherstation-collect.service",
            "timer_name": "weatherstation-collect.timer",
            "service_active_state": "inactive",
            "service_sub_state": "dead",
            "service_result": "success",
            "service_last_exit": "2026-12-31 12:00:00 UTC",
            "timer_status": "active",
        },
        now_fn=lambda: datetime(2026, 12, 31, 12, 30, tzinfo=timezone.utc),
    )
    server = create_server("127.0.0.1", 0, ctx)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", calls


def _get(url: str) -> tuple[int, str, bytes]:
    with urlopen(url, timeout=5) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read()


def _post_json(url: str, body: dict) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8")
    req = Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_index_uses_relative_api_paths_and_security_headers(tmp_path: Path) -> None:
    server, base, _ = _start_server(tmp_path / "deploy.env")
    try:
        status, ctype, body = _get(f"{base}/")
        assert status == 200
        assert "text/html" in ctype
        html = body.decode("utf-8")
        assert "./api/config" in html
        assert "./api/status" in html
        assert "./api/site" in html
        assert "./api/env" in html
        assert "./api/collect" in html
        assert '"/api/' not in html
    finally:
        server.shutdown()
        server.server_close()


def test_single_site_status_save_and_alerts_sparsity(tmp_path: Path) -> None:
    cfg_path = tmp_path / "site.json"
    out_path = tmp_path / "weather.json"
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        f'WEATHERSTATION_CONFIG_PATH={cfg_path}\n'
        f'WEATHERSTATION_SOURCES__NWS__USER_AGENT="(test-app, owner@example.org)"\n'
        f'WEATHERSTATION_PUBLISH__OUTPUT_PATH={out_path}\n',
        encoding="utf-8",
    )
    out_path.write_text(
        json.dumps(
            {
                "meta": {"generated_at_utc": "2026-12-31T12:00:00Z"},
                "location": {"name": "Seattle Test"},
                "sources": {"open_meteo": {"status": "ok"}, "nws": {"status": "degraded"}},
            }
        ),
        encoding="utf-8",
    )

    server, base, calls = _start_server(env_file)
    try:
        # Status reports timer, collector, and on-disk snapshot metadata.
        st_code, _, st_raw = _get(f"{base}/api/status")
        assert st_code == 200
        st = json.loads(st_raw.decode("utf-8"))
        assert st["mode"] == "single"
        assert st["user_agent_warning"] is False
        assert st["collector"]["timer_status"] == "active"
        assert len(st["snapshots"]) == 1
        assert st["snapshots"][0]["location"] == "Seattle Test"
        assert st["snapshots"][0]["age_minutes"] == 30.0
        assert st["snapshots"][0]["sources"] == {"open_meteo": "ok", "nws": "degraded"}

        # Save valid site config with blank alerts -> omitted so for_latitude() stays active.
        code, res = _post_json(
            f"{base}/api/site",
            {
                "config": {
                    "site": {
                        "name": "Blewett Pass",
                        "latitude": 47.3482,
                        "longitude": -120.6734,
                        "elevation_m": 1308,
                        "timezone": "America/Los_Angeles",
                    },
                    "alerts": {"aurora_kp_min": "", "heat_uv_index_min": None},
                },
                "collect": True,
            },
        )
        assert code == 200
        assert res["ok"] is True
        assert res["triggered"] is True
        assert calls == ["collect"]

        saved_raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert "alerts" not in saved_raw
        loaded = load_config(cfg_path)
        assert loaded.alerts.for_latitude(47.3482).aurora_kp_min == 5.0
        assert loaded.alerts.for_latitude(40.0).aurora_kp_min == AlertThresholds().for_latitude(40.0).aurora_kp_min

        # Invalid site config returns 400 and preserves previous file content.
        before = cfg_path.read_text(encoding="utf-8")
        bad_code, bad_res = _post_json(
            f"{base}/api/site",
            {"config": {"site": {"name": "Bad", "latitude": 999, "longitude": 0, "timezone": "UTC"}}},
        )
        assert bad_code == 400
        assert "error" in bad_res
        assert cfg_path.read_text(encoding="utf-8") == before
        assert len(calls) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_multi_site_create_switch_and_path_traversal_blocked(tmp_path: Path) -> None:
    sites_dir = tmp_path / "sites"
    out_dir = tmp_path / "out"
    sites_dir.mkdir()
    out_dir.mkdir()
    (sites_dir / "alpha.json").write_text(
        json.dumps(
            {
                "site": {
                    "name": "Alpha",
                    "latitude": 47.6,
                    "longitude": -122.3,
                    "timezone": "America/Los_Angeles",
                }
            }
        ),
        encoding="utf-8",
    )
    (out_dir / "alpha.json").write_text(
        json.dumps(
            {
                "meta": {"generated_at_utc": "2026-12-31T12:15:00Z"},
                "location": {"name": "Alpha"},
                "sources": {"open_meteo": {"status": "ok"}},
            }
        ),
        encoding="utf-8",
    )
    (out_dir / "index.json").write_text(
        json.dumps({"sites": [{"id": "alpha", "file": "alpha.json"}]}),
        encoding="utf-8",
    )

    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        f"WEATHERSTATION_CONFIG_DIR={sites_dir}\n"
        f"WEATHERSTATION_PUBLISH__OUTPUT_DIR={out_dir}\n",
        encoding="utf-8",
    )

    server, base, _ = _start_server(env_file)
    try:
        _, _, raw_st = _get(f"{base}/api/status")
        st = json.loads(raw_st.decode("utf-8"))
        assert st["mode"] == "multi"
        assert st["user_agent_warning"] is True
        assert st["snapshots"][0]["location"] == "Alpha"

        _, _, raw_cfg = _get(f"{base}/api/config?site=alpha.json")
        cfg_data = json.loads(raw_cfg.decode("utf-8"))
        assert cfg_data["site_files"] == ["alpha.json"]
        assert cfg_data["active_site"] == "alpha.json"
        assert cfg_data["site_config"]["site"]["name"] == "Alpha"

        # Create a new site -> <slug>.json
        c_code, c_res = _post_json(
            f"{base}/api/site",
            {
                "create": True,
                "config": {
                    "site": {
                        "name": "Beta Ridge",
                        "latitude": 48.0,
                        "longitude": -121.0,
                        "timezone": "America/Los_Angeles",
                    }
                },
            },
        )
        assert c_code == 200
        assert c_res["file"] == "beta_ridge.json"
        assert (sites_dir / "beta_ridge.json").is_file()

        # Path traversal attempts are rejected.
        for bad_name in ("../evil.json", "sub/evil.json", ".hidden.json", "index.json"):
            bad_code, _ = _post_json(
                f"{base}/api/site",
                {
                    "site_file": bad_name,
                    "config": {
                        "site": {
                            "name": "Evil",
                            "latitude": 0.0,
                            "longitude": 0.0,
                            "timezone": "UTC",
                        }
                    },
                },
            )
            assert bad_code == 400, f"Expected 400 for {bad_name}"

            _, _, traversal_raw = _get(f"{base}/api/config?site={bad_name}")
            traversal_data = json.loads(traversal_raw.decode("utf-8"))
            assert traversal_data["config_error"] is not None
    finally:
        server.shutdown()
        server.server_close()


def test_env_save_preserves_unmanaged_keys_quotes_ua_and_sets_mode_0600(tmp_path: Path) -> None:
    env_file = tmp_path / "deploy.env"
    env_file.write_text('CUSTOM_TOKEN="keep-me"\n', encoding="utf-8")

    server, base, _ = _start_server(env_file)
    try:
        code, res = _post_json(
            f"{base}/api/env",
            {
                "env": {
                    "WEATHERSTATION_SOURCES__NWS__USER_AGENT": "(my-station, ops@example.org)",
                    "WEATHERSTATION_SOURCES__SNOTEL__DURATION": "DAILY",
                }
            },
        )
        assert code == 200
        assert res["ok"] is True

        mode = stat.S_IMODE(env_file.stat().st_mode)
        assert mode == 0o600

        # File must source cleanly in bash and preserve custom key + quoted UA.
        proc = subprocess.run(
            [
                "bash",
                "-c",
                f'set -euo pipefail; set -a; source "{env_file}"; '
                'printf "%s|%s|%s" "$WEATHERSTATION_SOURCES__NWS__USER_AGENT" '
                '"$WEATHERSTATION_SOURCES__SNOTEL__DURATION" "$CUSTOM_TOKEN"',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == "(my-station, ops@example.org)|daily|keep-me"

        # Newlines and invalid duration are rejected.
        bad_nl, _ = _post_json(
            f"{base}/api/env",
            {"env": {"WEATHERSTATION_SOURCES__NWS__USER_AGENT": "a\nb"}},
        )
        assert bad_nl == 400

        bad_dur, _ = _post_json(
            f"{base}/api/env",
            {"env": {"WEATHERSTATION_SOURCES__SNOTEL__DURATION": "weekly"}},
        )
        assert bad_dur == 400
    finally:
        server.shutdown()
        server.server_close()


def test_collect_endpoint_and_oversized_body(tmp_path: Path) -> None:
    server, base, calls = _start_server(tmp_path / "deploy.env")
    try:
        c_code, c_res = _post_json(f"{base}/api/collect", {})
        assert c_code == 200
        assert c_res["ok"] is True
        assert calls == ["collect"]

        big_code, big_res = _post_json(
            f"{base}/api/env",
            {"env": {"WEATHERSTATION_SOURCES__NWS__USER_AGENT": "x" * (MAX_BODY_BYTES + 10)}},
        )
        assert big_code == 400
        assert "exceeds" in big_res["error"]
    finally:
        server.shutdown()
        server.server_close()

    # Failing trigger surfaces 500 cleanly.
    server2, base2, _ = _start_server(
        tmp_path / "deploy2.env",
        trigger_result=(False, "sudo denied"),
    )
    try:
        f_code, f_res = _post_json(f"{base2}/api/collect", {})
        assert f_code == 500
        assert "sudo denied" in f_res["error"]
    finally:
        server2.shutdown()
        server2.server_close()


def test_update_portal_index_single_and_multi_app(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parent.parent / "deploy" / "update-portal-index.sh"
    portal_dir = tmp_path / "portal.d"
    www_dir = tmp_path / "www"
    portal_dir.mkdir()

    (portal_dir / "feed.conf").write_text(
        "# portal-title: weather-feed\n"
        "# portal-path: /feed/\n"
        "# portal-description: Collector & settings\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["bash", str(script), "--portal-dir", str(portal_dir), "--www-dir", str(www_dir)],
        check=True,
    )
    root_conf = (portal_dir / "00-root.conf").read_text(encoding="utf-8")
    assert "return 302 /feed/;" in root_conf

    # Adding weather_inky turns / into a shared portal index page.
    (portal_dir / "inky.conf").write_text(
        "# portal-title: weather_inky <pi>\n"
        "# portal-path: /inky/\n"
        "# portal-description: E-ink display & preview\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["bash", str(script), "--portal-dir", str(portal_dir), "--www-dir", str(www_dir)],
        check=True,
    )
    root_conf = (portal_dir / "00-root.conf").read_text(encoding="utf-8")
    assert "try_files /index.html =404;" in root_conf
    index_html = (www_dir / "index.html").read_text(encoding="utf-8")
    assert 'href="/feed/"' in index_html
    assert 'href="/inky/"' in index_html
    assert "weather_inky &lt;pi&gt;" in index_html
    assert "E-ink display &amp; preview" in index_html
