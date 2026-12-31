"""Unified WeatherStation CLI (`collect`, `publish`, `snotel-sync`, `verify`, `migrate-config`, `schema`, `web`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .aggregator import build_weather_snapshot
from .config import CONFIG_DIR_ENV, WeatherStationConfig, load_config, load_configs_from_dir
from .formatting import atomic_write_text, to_compact_json, to_deterministic_json
from .migrate import parse_dotenv_file, render_env_file, translate_legacy_config
from .publish import (
    LOCK_EXIT_CODE,
    PublishLockError,
    build_directory_manifest,
    companion_snowpack_path,
    degraded_sources,
    load_previous_snapshot,
    run_publish,
    run_publish_many,
)
from .schema import export_json_schema
from .sources.snotel import (
    Duration,
    build_snowpack_history,
    clean_outliers,
    replace_history,
    update_history,
)
from .verification import VerificationLogStore, format_score_report
from .web import (
    DEFAULT_COLLECT_SERVICE,
    DEFAULT_COLLECT_TIMER,
    DEFAULT_ENV_FILE,
    DEFAULT_HOST,
    DEFAULT_PORT,
    run_server,
)

logger = logging.getLogger(__name__)


def _apply_publish_overrides(config: WeatherStationConfig, args: argparse.Namespace) -> WeatherStationConfig:
    publish_updates: dict[str, Any] = {}
    git_updates: dict[str, Any] = {}

    if getattr(args, "out", None) is not None:
        publish_updates["output_path"] = args.out
    if getattr(args, "output_dir", None) is not None:
        publish_updates["output_dir"] = args.output_dir
    if getattr(args, "no_previous", False):
        publish_updates["use_existing_as_previous"] = False
    if getattr(args, "skip_if_unchanged", False):
        publish_updates["skip_if_unchanged"] = True
    if getattr(args, "heartbeat_minutes", None) is not None:
        publish_updates["heartbeat_minutes"] = args.heartbeat_minutes
    if getattr(args, "no_git", False):
        git_updates["repo_dir"] = None
        git_updates["push"] = False
    else:
        if getattr(args, "git_repo_dir", None) is not None:
            git_updates["repo_dir"] = args.git_repo_dir
        if getattr(args, "push", False):
            git_updates["push"] = True
        if getattr(args, "no_push", False):
            git_updates["push"] = False

    if git_updates:
        publish_updates["git"] = config.publish.git.model_copy(update=git_updates)
    if not publish_updates:
        return config
    return config.model_copy(update={"publish": config.publish.model_copy(update=publish_updates)})


def _resolve_configs(args: argparse.Namespace) -> tuple[list[WeatherStationConfig], bool]:
    """Load either a directory of site configs or a single site config."""
    config_dir: Path | None = getattr(args, "config_dir", None)
    if config_dir is None and getattr(args, "config", None) is None:
        env_dir = os.environ.get(CONFIG_DIR_ENV, "").strip()
        if env_dir:
            config_dir = Path(env_dir)

    if config_dir is not None:
        return load_configs_from_dir(config_dir), True
    return [load_config(getattr(args, "config", None))], False


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="weatherstation",
        description="WeatherStation snapshot collector, publisher, and operational utilities.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # collect
    p_collect = sub.add_parser("collect", help="Collect one or more weather snapshots and write JSON.")
    p_collect.add_argument("--config", type=Path, default=None, help="Path to a single WeatherStationConfig JSON")
    p_collect.add_argument("--config-dir", type=Path, default=None, help="Directory of site JSON configs (multi-site)")
    p_collect.add_argument("--out", type=Path, default=None, help="Output JSON file path (single-site)")
    p_collect.add_argument("--output-dir", type=Path, default=None, help="Output directory for <slug>.json + index.json")
    p_collect.add_argument("--previous", type=Path, default=None, help="Optional prior snapshot for stale carryover (single-site)")

    # publish
    p_pub = sub.add_parser("publish", help="Overlap-safe collect, atomic write, and optional Git publish.")
    p_pub.add_argument("--config", type=Path, default=None, help="Path to a single WeatherStationConfig JSON")
    p_pub.add_argument("--config-dir", type=Path, default=None, help="Directory of site JSON configs (multi-site)")
    p_pub.add_argument("--out", type=Path, default=None, help="Output JSON file path override (single-site)")
    p_pub.add_argument("--output-dir", type=Path, default=None, help="Output directory for <slug>.json + index.json")
    p_pub.add_argument("--previous", type=Path, default=None, help="Prior snapshot path override (single-site)")
    p_pub.add_argument("--no-previous", action="store_true", help="Disable stale carryover from existing output")
    p_pub.add_argument("--skip-if-unchanged", action="store_true", help="Skip write/commit when unchanged within heartbeat")
    p_pub.add_argument("--heartbeat-minutes", type=int, default=None, help="Heartbeat interval in minutes")
    p_pub.add_argument("--git-repo-dir", type=Path, default=None, help="Override config.publish.git.repo_dir")
    p_pub.add_argument("--no-git", action="store_true", help="Write locally only; disable Git commit and push")
    p_pub.add_argument("--push", action="store_true", help="Push commit to configured Git remote/branch")
    p_pub.add_argument("--no-push", action="store_true", help="Do not push commit even if config.publish.git.push=true")
    p_pub.add_argument("--dry-run", action="store_true", help="Collect without modifying files or Git")

    # snotel-sync
    p_snotel = sub.add_parser("snotel-sync", help="Backfill or update local SNOTEL SQLite history.")
    p_snotel.add_argument("--config", type=Path, default=None, help="Path to WeatherStationConfig JSON")
    p_snotel.add_argument("--config-dir", type=Path, default=None, help="Directory of site JSON configs")
    p_snotel.add_argument("--mode", choices=("replace", "update"), default="update", help="Sync mode (default: update)")
    p_snotel.add_argument("--clean-outliers", action="store_true", help="Null obvious sensor spikes after sync")
    p_snotel.add_argument("--db", type=Path, default=None, help="SQLite DB path override")
    p_snotel.add_argument("--triplet", default=None, help="SNOTEL station triplet override")
    p_snotel.add_argument("--duration", choices=("daily", "hourly"), default=None, help="Duration override")

    # snowpack-history
    p_hist = sub.add_parser("snowpack-history", help="Build companion <slug>.snowpack.json from SNOTEL SQLite DB.")
    p_hist.add_argument("--config", type=Path, default=None, help="Path to WeatherStationConfig JSON")
    p_hist.add_argument("--db", type=Path, default=None, help="SQLite DB path override")
    p_hist.add_argument("--triplet", default=None, help="SNOTEL station triplet override")
    p_hist.add_argument("--out", type=Path, default=None, help="Output companion JSON path")
    p_hist.add_argument("--baseline-years", type=int, default=None, help="Trailing baseline window in years")

    # verify
    p_verify = sub.add_parser("verify", help="Score archived forecasts against ground-truth observations.")
    p_verify.add_argument("--db", type=Path, required=True, help="Path to verification SQLite DB")
    p_verify.add_argument("--days", type=int, default=90, help="Lookback window in days (0 for all time)")
    p_verify.add_argument("--metric", default=None, help="Optional metric filter")
    p_verify.add_argument("--source", default=None, help="Optional forecast source filter")
    p_verify.add_argument("--obs-source", default=None, help="Optional observation source filter")
    p_verify.add_argument("--site", default=None, help="Optional site_id filter")
    p_verify.add_argument("--tolerance-minutes", type=int, default=30, help="Sub-daily match tolerance in minutes")
    p_verify.add_argument("--json", action="store_true", help="Emit scores as JSON")

    # migrate-config
    p_mig = sub.add_parser("migrate-config", help="Translate legacy flat site JSON (+ .env) to WeatherStationConfig.")
    p_mig.add_argument("--old-config", type=Path, required=True, help="Legacy flat SiteConfig JSON")
    p_mig.add_argument("--old-env", type=Path, default=None, help="Optional legacy deploy/.env")
    p_mig.add_argument("--out", type=Path, required=True, help="Output WeatherStationConfig JSON path")
    p_mig.add_argument("--out-env", type=Path, default=None, help="Optional minimal new deploy/.env output")
    p_mig.add_argument("--include-user-agent-in-json", action="store_true", help="Store User-Agent directly in JSON")

    # schema
    p_schema = sub.add_parser("schema", help="Export WeatherSnapshot JSON Schema.")
    p_schema.add_argument("--out", type=Path, default=Path("schema/weather_snapshot.schema.json"), help="Output path")

    # web
    p_web = sub.add_parser("web", help="Run the lightweight configuration web UI.")
    p_web.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE, help=f"Path to deploy/.env (default: {DEFAULT_ENV_FILE})")
    p_web.add_argument("--config", type=Path, default=None, help="Optional single site config JSON override")
    p_web.add_argument("--host", type=str, default=DEFAULT_HOST, help=f"Bind address (default: {DEFAULT_HOST})")
    p_web.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default: {DEFAULT_PORT})")
    p_web.add_argument("--service", type=str, default=DEFAULT_COLLECT_SERVICE, help=f"systemd service to trigger (default: {DEFAULT_COLLECT_SERVICE}; empty to disable)")
    p_web.add_argument("--timer", type=str, default=DEFAULT_COLLECT_TIMER, help=f"systemd timer to inspect (default: {DEFAULT_COLLECT_TIMER}; empty to disable)")
    p_web.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    return parser


def _cmd_collect(args: argparse.Namespace) -> int:
    configs, is_dir = _resolve_configs(args)
    output_dir = args.output_dir or configs[0].publish.output_dir
    if is_dir or output_dir is not None:
        target_dir = output_dir or Path("data/weather")

        async def _collect_all() -> None:
            entries = []
            snapshots = await asyncio.gather(
                *(
                    build_weather_snapshot(
                        cfg,
                        previous_snapshot=load_previous_snapshot(target_dir / f"{cfg.site.slug}.json"),
                    )
                    for cfg in configs
                )
            )
            for cfg, snap in zip(configs, snapshots):
                out_file = target_dir / f"{cfg.site.slug}.json"
                atomic_write_text(out_file, to_deterministic_json(snap))
                entries.append((cfg, snap, out_file.name, degraded_sources(snap)))
                print(f"Wrote {out_file}")
            run_ts = max(snap.meta.generated_at_utc for snap in snapshots)
            manifest_path = target_dir / "index.json"
            manifest = build_directory_manifest(entries, generated_at_utc=run_ts)
            atomic_write_text(manifest_path, to_deterministic_json(manifest))
            print(f"Wrote {manifest_path}")

        asyncio.run(_collect_all())
        return 0

    config = configs[0]
    out_path: Path = args.out or config.publish.output_path
    previous = load_previous_snapshot(args.previous)
    snapshot = asyncio.run(build_weather_snapshot(config, previous_snapshot=previous))
    atomic_write_text(out_path, to_deterministic_json(snapshot))
    print(f"Wrote {out_path}")
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    raw_configs, is_dir = _resolve_configs(args)
    configs = [_apply_publish_overrides(cfg, args) for cfg in raw_configs]
    use_multi = is_dir or args.output_dir is not None or configs[0].publish.output_dir is not None

    if use_multi:
        try:
            multi = asyncio.run(
                run_publish_many(
                    configs,
                    output_dir=args.output_dir or configs[0].publish.output_dir,
                    dry_run=args.dry_run,
                )
            )
        except PublishLockError as exc:
            logger.warning("%s", exc)
            return LOCK_EXIT_CODE

        if multi.dry_run:
            print(f"Dry run complete for {len(multi.site_results)} sites in {multi.output_dir} ({multi.generated_at_utc})")
        else:
            wrote = sum(1 for r in multi.site_results if r.wrote_file)
            skipped = sum(1 for r in multi.site_results if r.skipped_unchanged)
            summary = f"Published {wrote} site(s) ({skipped} unchanged) to {multi.output_dir} ({multi.generated_at_utc})"
            if multi.committed:
                summary += f", committed {(multi.commit_sha or '')[:10]}"
            if multi.pushed:
                summary += ", pushed"
                if multi.rebased_on_push:
                    summary += " (after rebase)"
            print(summary)
        return 0

    config = configs[0]
    try:
        result = asyncio.run(
            run_publish(
                config,
                dry_run=args.dry_run,
                previous_path=args.previous,
            )
        )
    except PublishLockError as exc:
        logger.warning("%s", exc)
        return LOCK_EXIT_CODE

    if result.dry_run:
        print(f"Dry run complete for {result.output_path} ({result.generated_at_utc})")
    elif result.skipped_unchanged:
        print(f"Skipped unchanged snapshot for {result.output_path} ({result.generated_at_utc})")
    else:
        summary = f"Wrote {result.output_path} ({result.generated_at_utc})"
        if result.committed:
            summary += f", committed {(result.commit_sha or '')[:10]}"
        if result.pushed:
            summary += ", pushed"
            if result.rebased_on_push:
                summary += " (after rebase)"
        print(summary)
    return 0


def _cmd_snotel_sync(args: argparse.Namespace) -> int:
    configs, _ = _resolve_configs(args)
    seen_triplets: set[tuple[str, Path, str]] = set()
    targets: list[tuple[str, Path, str, str]] = []
    for cfg in configs:
        snotel_cfg = cfg.sources.snotel
        triplet = args.triplet or snotel_cfg.triplet
        db_path = args.db or snotel_cfg.db_path
        duration = (args.duration or snotel_cfg.duration).upper()
        user_agent = cfg.sources.effective_user_agent or "weatherstation-snotel"
        if not triplet:
            continue
        if db_path is None:
            raise SystemExit("No SNOTEL DB path configured (set sources.snotel.db_path or pass --db)")
        key = (triplet, db_path, duration)
        if key not in seen_triplets:
            seen_triplets.add(key)
            targets.append((triplet, db_path, duration, user_agent))

    if not targets:
        raise SystemExit("No SNOTEL triplet configured (set sources.snotel.triplet or pass --triplet)")

    async def _run() -> None:
        for triplet, db_path, duration, user_agent in targets:
            if args.mode == "replace":
                changed = await replace_history(
                    db_path=db_path,
                    station_triplet=triplet,
                    duration=duration,
                    user_agent=user_agent,
                )
            else:
                changed = await update_history(
                    db_path=db_path,
                    station_triplet=triplet,
                    duration=duration,
                    user_agent=user_agent,
                )
            print(f"SNOTEL {args.mode} ({triplet}, {duration}) changed={changed}")
            if args.clean_outliers:
                nulled = await clean_outliers(db_path=db_path, station_triplet=triplet, duration=duration)
                print(f"Outliers nulled ({triplet}): {nulled}")

    asyncio.run(_run())
    return 0


def _cmd_snowpack_history(args: argparse.Namespace) -> int:
    cfg = load_config(args.config) if args.config is not None else None
    triplet = args.triplet or (cfg.sources.snotel.triplet if cfg is not None else None)
    db_path = args.db or (cfg.sources.snotel.db_path if cfg is not None else None)
    baseline_years = args.baseline_years or (
        cfg.sources.snotel.history_baseline_years if cfg is not None else 20
    )
    if not triplet:
        raise SystemExit("No SNOTEL triplet configured (pass --triplet or --config)")
    if db_path is None:
        raise SystemExit("No SNOTEL DB path configured (pass --db or --config)")
    if args.out is not None:
        out_path = args.out
    elif cfg is not None:
        out_path = companion_snowpack_path(cfg.publish.output_path)
    else:
        out_path = Path("snowpack_history.json")

    history = asyncio.run(
        build_snowpack_history(
            db_path,
            triplet,
            duration=Duration.DAILY,
            baseline_years=baseline_years,
        )
    )
    if history is None:
        raise SystemExit(f"Insufficient SNOTEL history in {db_path} for {triplet} (need >= 5 complete water years)")

    payload = to_compact_json(history)
    atomic_write_text(out_path, payload)
    stats = history.season_stats
    print(
        f"Wrote {out_path} ({len(payload.encode('utf-8'))} bytes): "
        f"POR {history.meta.por_start_year}-{history.meta.por_end_year} (n={history.meta.por_year_count}), "
        f"baseline {history.meta.baseline_start_year}-{history.meta.baseline_end_year}, "
        f"onset med={stats.sustained_onset.median}, peak med={stats.peak_swe_date.median} "
        f"({stats.peak_swe_mm.median} mm), melt-out med={stats.melt_out.median}"
    )
    if history.trajectory is not None:
        o = history.trajectory.outlook
        if o.mode == "fall_persistence":
            print(
                f"Outlook [{o.as_of_date}] fall_persistence: "
                f"swe={o.current_swe_mm} mm, melt_off_prob={o.melt_off_probability}, "
                f"expected_clear={o.expected_melt_off_date}"
            )
        elif o.mode == "spring_meltout" and o.predicted_meltout_date is not None:
            m = o.predicted_meltout_date
            print(
                f"Outlook [{o.as_of_date}] spring_meltout: "
                f"swe={o.current_swe_mm} mm, p10={m.p10}, p25={m.p25}, median={m.median}, "
                f"p75={m.p75}, p90={m.p90}"
            )
        else:
            print(f"Outlook [{o.as_of_date}] {o.mode}: swe={o.current_swe_mm} mm")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    store = VerificationLogStore(args.db)
    days = args.days if args.days and args.days > 0 else None
    scores = store.compute_scores(
        days=days,
        metric=args.metric,
        source=args.source,
        obs_source=args.obs_source,
        site_id=args.site,
        match_tolerance_minutes=args.tolerance_minutes,
    )
    if args.json:
        print(json.dumps([asdict(s) for s in scores], indent=2, ensure_ascii=False))
    else:
        print(format_score_report(scores, days=days))
    return 0


def _cmd_migrate(args: argparse.Namespace) -> int:
    legacy_site = json.loads(args.old_config.read_text(encoding="utf-8"))
    if not isinstance(legacy_site, dict):
        raise ValueError(f"Legacy config must be a JSON object: {args.old_config}")
    legacy_env = parse_dotenv_file(args.old_env) if args.old_env is not None else None
    config, rec_env = translate_legacy_config(
        legacy_site,
        legacy_env,
        include_user_agent_in_json=args.include_user_agent_in_json,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(config.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote migrated config to {args.out}")
    if args.out_env is not None:
        args.out_env.parent.mkdir(parents=True, exist_ok=True)
        args.out_env.write_text(render_env_file(args.out.resolve(), rec_env), encoding="utf-8")
        print(f"Wrote env file to {args.out_env}")
    return 0


def _cmd_schema(args: argparse.Namespace) -> int:
    out = export_json_schema(args.out)
    print(f"Wrote {out}")
    return 0


def _cmd_web(args: argparse.Namespace) -> int:
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)
    return run_server(
        env_file=args.env_file,
        config_path=args.config,
        host=args.host,
        port=args.port,
        collect_service=args.service,
        collect_timer=args.timer,
    )


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = _build_parser().parse_args(argv)
    dispatch = {
        "collect": _cmd_collect,
        "publish": _cmd_publish,
        "snotel-sync": _cmd_snotel_sync,
        "snowpack-history": _cmd_snowpack_history,
        "verify": _cmd_verify,
        "migrate-config": _cmd_migrate,
        "schema": _cmd_schema,
        "web": _cmd_web,
    }
    return dispatch[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
