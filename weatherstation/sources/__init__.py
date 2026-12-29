"""Data source adapters and uniform collection contract for WeatherStation."""

from .astronomy.adapter import AstronomySourceAdapter
from .base import (
    CwopConditionsInput,
    OpenMeteoConditionsInput,
    SnotelConditionsInput,
    SourceAdapter,
    SourceClients,
    SourceContext,
    SourceContribution,
    SourceResult,
    merge_contributions,
    run_source,
)
from .nws.adapter import CWOPSourceAdapter, NWSSourceAdapter
from .open_meteo.adapter import OpenMeteoSourceAdapter
from .snotel.adapter import SnotelSourceAdapter


def default_adapters() -> tuple[SourceAdapter, ...]:
    """Return the default built-in weather and astronomy source adapters."""
    return (
        OpenMeteoSourceAdapter(),
        NWSSourceAdapter(),
        CWOPSourceAdapter(),
        SnotelSourceAdapter(),
        AstronomySourceAdapter(),
    )


__all__ = [
    "AstronomySourceAdapter",
    "CWOPSourceAdapter",
    "CwopConditionsInput",
    "NWSSourceAdapter",
    "OpenMeteoConditionsInput",
    "OpenMeteoSourceAdapter",
    "SnotelConditionsInput",
    "SnotelSourceAdapter",
    "SourceAdapter",
    "SourceClients",
    "SourceContext",
    "SourceContribution",
    "SourceResult",
    "default_adapters",
    "merge_contributions",
    "run_source",
]
