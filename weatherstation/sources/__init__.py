"""Data source adapters and uniform collection contract for WeatherStation."""

from .astronomy.adapter import AstronomySourceAdapter
from .base import SourceAdapter, SourceClients, SourceContext, SourceContribution, SourceResult, run_source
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
    "NWSSourceAdapter",
    "OpenMeteoSourceAdapter",
    "SnotelSourceAdapter",
    "SourceAdapter",
    "SourceClients",
    "SourceContext",
    "SourceContribution",
    "SourceResult",
    "default_adapters",
    "run_source",
]
