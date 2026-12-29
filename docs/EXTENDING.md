# Extending WeatherStation

WeatherStation keeps its core thin by pushing every external quirk to the edges. The aggregator knows nothing about NWS GeoJSON, SNOTEL CSVs, or SWPC solar wind—it just runs a list of `SourceAdapter`s concurrently, hands their readings to the priority resolver, and runs a list of `AlertRule`s over the result.

## Architecture at a Glance

```
WeatherStationConfig
        │
        ▼
  SourceContext ──► [ SourceAdapter, ... ]  (run concurrently via run_source)
                           │
                           ▼
               SourceResult (status + SourceContribution)
                           │
                           ▼
           resolve_current_conditions()  +  evaluate_synthetic_alerts(rules=...)
                           │
                           ▼
                    WeatherSnapshot
```

Every source runs through `run_source()` in [weatherstation/sources/base.py](../weatherstation/sources/base.py), which handles four things uniformly so adapters don't have to:
1. Skipping disabled sources (`status="disabled"`).
2. Enforcing `config.sources.timeout_seconds`.
3. Catching exceptions so one dead API never blanks the snapshot.
4. Calling `adapter.carryover(ctx, error)` to reuse stale data from `previous_snapshot` before falling back to `status="offline"`.

---

## Adding a New Data Source

Implement the `SourceAdapter` protocol from `weatherstation.sources.base`:

```python
from weatherstation.formatting import SourceStatus
from weatherstation.sources.base import SourceContext, SourceContribution, SourceResult


class MySensorAdapter:
    name = "my_sensor"

    def is_enabled(self, ctx: SourceContext) -> bool:
        # Return False when unconfigured or explicitly disabled
        return True

    async def fetch(self, ctx: SourceContext) -> SourceResult:
        # Use weatherstation.http.request_with_retry for resilient HTTP calls
        # and weatherstation.formatting.to_utc_iso / round_opt for canonical output.
        return SourceResult(
            name=self.name,
            status=SourceStatus(
                status="ok",
                fetched_at_utc=ctx.generated_at_utc,
                data_timestamp_utc=ctx.generated_at_utc,
            ),
            contribution=SourceContribution(),
        )

    def carryover(self, ctx: SourceContext, error: str) -> SourceResult | None:
        # Return a status="stale" SourceResult reusing ctx.previous_snapshot,
        # or None if stale carryover doesn't make sense (e.g. live wind).
        return None
```

### Wiring It In

- **Ad-hoc / custom runner:** Pass your adapter list directly to `build_weather_snapshot`:
  ```python
  from weatherstation.aggregator import build_weather_snapshot
  from weatherstation.sources import default_adapters

  snapshot = await build_weather_snapshot(
      config,
      adapters=[*default_adapters(), MySensorAdapter()],
  )
  ```
- **Built-in source:**
  1. Add a strict `_ConfigModel` block under `SourcesConfig` in [weatherstation/config.py](../weatherstation/config.py). JSON validation and `WEATHERSTATION_SOURCES__<NAME>__*` env overrides come for free—no loader changes needed.
  2. If the source adds a new top-level snapshot section, add the Pydantic model to [weatherstation/schema.py](../weatherstation/schema.py), expose the field on `SourceContribution` in [weatherstation/sources/base.py](../weatherstation/sources/base.py), wire it in [weatherstation/aggregator.py](../weatherstation/aggregator.py), and regenerate `schema/weather_snapshot.schema.json` via `weatherstation schema`.
  3. Register the adapter in `default_adapters()` in [weatherstation/sources/__init__.py](../weatherstation/sources/__init__.py).

### Conventions Worth Keeping

- **Units:** Convert at the adapter boundary using `weatherstation_units` (`°C`, `m`, `mm`, `m/s`, `hPa`). Nothing downstream should guess whether a float is inches or millimeters.
- **HTTP:** Use `request_with_retry()` and `per_attempt_timeout()` from [weatherstation/http.py](../weatherstation/http.py) so transient 429/5xx errors retry inside the per-source timeout budget.
- **Standalone vs. app-direct sources:** Only introduce a separate internal model layer when a module has independent reuse outside `WeatherSnapshot`:
  - `weatherstation_nws/` — Standalone async NWS client; must not depend on `weatherstation.*` or speak `WeatherSnapshot` schema. Wrapped by `weatherstation/sources/nws/`.
  - `weatherstation_units/` — Zero-dependency canonical metric units shared across packages.
  - `weatherstation/sources/snotel/` — Keeps its own domain models and SQLite archive because the SNOTEL DB is shared with other consumers; `sources.snotel.update_db` defaults to `false` (read-only on collection) and can be enabled explicitly per site config (e.g., `sites/old_blewett_pass.json`) to keep the DB incrementally updated without overwhelming NRCS.
  - `weatherstation/sources/astronomy/` — Keeps its own domain models (`swpc.py` async NOAA SWPC client and `events.py` solar-longitude meteor solver) because both are reusable domain libraries.
  - `weatherstation/sources/open_meteo/` — App-direct: hardcodes this project's exact variable bundle and speaks canonical schema/observation models directly rather than maintaining a parallel model hierarchy.
- **Offline tests:** Accept an optional `httpx.AsyncClient` (or inject via `SourceClients`) so unit tests run offline against `httpx.MockTransport`.

---

## Adding a Synthetic Alert Rule

Synthetic alerts in [weatherstation/alerts.py](../weatherstation/alerts.py) are pure functions from `AlertContext` to `Sequence[SyntheticAlert]`:

```python
from collections.abc import Sequence
from weatherstation.alerts import AlertContext, DEFAULT_ALERT_RULES, evaluate_synthetic_alerts
from weatherstation.schema import SyntheticAlert


def evaluate_freeze_rule(ctx: AlertContext) -> Sequence[SyntheticAlert]:
    temp = ctx.current.temperature.value
    if temp is None or temp > 0.0:
        return ()
    return (
        SyntheticAlert(
            id="subfreezing",
            category="cold",
            severity="advisory",
            tone="hazard",
            title="Sub-Freezing Conditions",
            summary=f"Current temperature is {temp:.1f}°C.",
            valid_from_utc=ctx.generated_at_utc,
            metrics={"temperature_c": temp},
        ),
    )


alerts = evaluate_synthetic_alerts(
    ...,
    rules=(*DEFAULT_ALERT_RULES, evaluate_freeze_rule),
)
```

Keep rules deterministic: read `ctx.now_utc`, `ctx.generated_at_utc`, and `ctx.thresholds` instead of calling `datetime.now()` or hardcoding site-specific limits. Any new field added to `AlertThresholds` is automatically configurable in JSON and via `WEATHERSTATION_ALERTS__<FIELD>`.
