"""Shared metric-first typed unit quantities and explicit input-unit conversions."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

METERS_PER_FOOT = 0.3048
METERS_PER_INCH = 0.0254
MPS_PER_KMH = 1.0 / 3.6
MPS_PER_MPH = 0.44704
MPS_PER_KNOT = 1852.0 / 3600.0
HPA_PER_INHG = 33.863886666667

CANONICAL_METRIC_UNITS: dict[str, str] = {
    "temperature": "°C",
    "elevation": "m",
    "height": "m",
    "snow_depth": "m",
    "precipitation": "mm",
    "snowfall": "mm",
    "wind_speed": "m/s",
    "pressure": "hPa",
    "irradiance": "W/m²",
    "concentration": "µg/m³",
    "direction": "°",
    "percentage": "%",
}

CARDINAL_DIRECTIONS: tuple[str, ...] = (
    "N",
    "NNE",
    "NE",
    "ENE",
    "E",
    "ESE",
    "SE",
    "SSE",
    "S",
    "SSW",
    "SW",
    "WSW",
    "W",
    "WNW",
    "NW",
    "NNW",
)


def degrees_to_cardinal(degrees: float | int | None) -> str | None:
    """Convert an azimuth/wind direction in degrees into a 16-point compass cardinal."""
    if degrees is None:
        return None
    normalized = _finite_float(degrees, "Direction") % 360.0
    index = int((normalized + 11.25) // 22.5) % 16
    return CARDINAL_DIRECTIONS[index]


def _finite_float(value: float | int, label: str) -> float:
    numeric = float(value)
    if math.isnan(numeric) or math.isinf(numeric):
        raise ValueError(f"{label} must be finite, got {value!r}")
    return numeric


def _normalize_unit(unit: str) -> str:
    return unit.strip().lower()


@dataclass(frozen=True, slots=True, order=True)
class Temperature:
    """Typed temperature stored canonically in degrees Celsius."""

    celsius: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "celsius", _finite_float(self.celsius, "Temperature"))

    @property
    def c(self) -> float:
        return self.celsius

    @property
    def f(self) -> float:
        return (self.celsius * 9.0 / 5.0) + 32.0

    @property
    def k(self) -> float:
        return self.celsius + 273.15

    @classmethod
    def from_c(cls, value: float | int) -> "Temperature":
        return cls(_finite_float(value, "Temperature"))

    @classmethod
    def from_f(cls, value: float | int) -> "Temperature":
        return cls((_finite_float(value, "Temperature") - 32.0) * 5.0 / 9.0)

    @classmethod
    def from_k(cls, value: float | int) -> "Temperature":
        return cls(_finite_float(value, "Temperature") - 273.15)

    @classmethod
    def from_unit(cls, value: float | int, unit: str) -> "Temperature":
        norm = _normalize_unit(unit)
        if norm in {"c", "°c", "degc", "celsius", "wmounit:degc"}:
            return cls.from_c(value)
        if norm in {"f", "°f", "degf", "fahrenheit", "wmounit:degf"}:
            return cls.from_f(value)
        if norm in {"k", "kelvin", "wmounit:k"}:
            return cls.from_k(value)
        raise ValueError(f"Unsupported temperature unit: {unit!r}")

    @classmethod
    def from_optional(cls, value: Any, unit: str | None) -> "Temperature | None":
        if value is None:
            return None
        if not unit:
            raise ValueError("Explicit temperature unit is required when value is present")
        return cls.from_unit(value, unit)


@dataclass(frozen=True, slots=True, order=True)
class Length:
    """Typed length/depth/elevation stored canonically in meters."""

    meters: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "meters", _finite_float(self.meters, "Length"))

    @property
    def m(self) -> float:
        return self.meters

    @property
    def mm(self) -> float:
        return self.meters * 1000.0

    @property
    def cm(self) -> float:
        return self.meters * 100.0

    @property
    def km(self) -> float:
        return self.meters / 1000.0

    @property
    def ft(self) -> float:
        return self.meters / METERS_PER_FOOT

    @property
    def in_(self) -> float:
        return self.meters / METERS_PER_INCH

    def __add__(self, other: object) -> "Length":
        if not isinstance(other, Length):
            return NotImplemented
        return Length(self.meters + other.meters)

    def __sub__(self, other: object) -> "Length":
        if not isinstance(other, Length):
            return NotImplemented
        return Length(self.meters - other.meters)

    @classmethod
    def from_m(cls, value: float | int) -> "Length":
        return cls(_finite_float(value, "Length"))

    @classmethod
    def from_mm(cls, value: float | int) -> "Length":
        return cls(_finite_float(value, "Length") / 1000.0)

    @classmethod
    def from_cm(cls, value: float | int) -> "Length":
        return cls(_finite_float(value, "Length") / 100.0)

    @classmethod
    def from_km(cls, value: float | int) -> "Length":
        return cls(_finite_float(value, "Length") * 1000.0)

    @classmethod
    def from_ft(cls, value: float | int) -> "Length":
        return cls(_finite_float(value, "Length") * METERS_PER_FOOT)

    @classmethod
    def from_in(cls, value: float | int) -> "Length":
        return cls(_finite_float(value, "Length") * METERS_PER_INCH)

    @classmethod
    def from_unit(cls, value: float | int, unit: str) -> "Length":
        norm = _normalize_unit(unit)
        if norm in {"m", "meter", "meters", "metre", "metres", "wmounit:m"}:
            return cls.from_m(value)
        if norm in {"mm", "millimeter", "millimeters", "millimetre", "millimetres", "wmounit:mm"}:
            return cls.from_mm(value)
        if norm in {"cm", "centimeter", "centimeters", "centimetre", "centimetres", "wmounit:cm"}:
            return cls.from_cm(value)
        if norm in {"km", "kilometer", "kilometers", "kilometre", "kilometres", "wmounit:km"}:
            return cls.from_km(value)
        if norm in {"ft", "foot", "feet", "wmounit:ft_i"}:
            return cls.from_ft(value)
        if norm in {"in", "inch", "inches", "wmounit:in_i"}:
            return cls.from_in(value)
        raise ValueError(f"Unsupported length unit: {unit!r}")

    @classmethod
    def from_optional(cls, value: Any, unit: str | None) -> "Length | None":
        if value is None:
            return None
        if not unit:
            raise ValueError("Explicit length unit is required when value is present")
        return cls.from_unit(value, unit)


@dataclass(frozen=True, slots=True, order=True)
class Speed:
    """Typed speed stored canonically in meters per second."""

    meters_per_second: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "meters_per_second", _finite_float(self.meters_per_second, "Speed"))

    @property
    def mps(self) -> float:
        return self.meters_per_second

    @property
    def kmh(self) -> float:
        return self.meters_per_second / MPS_PER_KMH

    @property
    def mph(self) -> float:
        return self.meters_per_second / MPS_PER_MPH

    @property
    def knots(self) -> float:
        return self.meters_per_second / MPS_PER_KNOT

    @classmethod
    def from_mps(cls, value: float | int) -> "Speed":
        return cls(_finite_float(value, "Speed"))

    @classmethod
    def from_kmh(cls, value: float | int) -> "Speed":
        return cls(_finite_float(value, "Speed") * MPS_PER_KMH)

    @classmethod
    def from_mph(cls, value: float | int) -> "Speed":
        return cls(_finite_float(value, "Speed") * MPS_PER_MPH)

    @classmethod
    def from_knots(cls, value: float | int) -> "Speed":
        return cls(_finite_float(value, "Speed") * MPS_PER_KNOT)

    @classmethod
    def from_unit(cls, value: float | int, unit: str) -> "Speed":
        norm = _normalize_unit(unit)
        if norm in {"m/s", "mps", "m_s-1", "wmounit:m_s-1"}:
            return cls.from_mps(value)
        if norm in {"km/h", "kmh", "kph", "km_h-1", "wmounit:km_h-1"}:
            return cls.from_kmh(value)
        if norm in {"mph", "mp/h", "mi/h", "wmounit:mi_h-1"}:
            return cls.from_mph(value)
        if norm in {"kt", "kts", "kn", "knot", "knots", "wmounit:kt"}:
            return cls.from_knots(value)
        raise ValueError(f"Unsupported speed unit: {unit!r}")

    @classmethod
    def from_optional(cls, value: Any, unit: str | None) -> "Speed | None":
        if value is None:
            return None
        if not unit:
            raise ValueError("Explicit speed unit is required when value is present")
        return cls.from_unit(value, unit)


@dataclass(frozen=True, slots=True, order=True)
class Pressure:
    """Typed atmospheric pressure stored canonically in hectopascals (hPa)."""

    hectopascals: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "hectopascals", _finite_float(self.hectopascals, "Pressure"))

    @property
    def hpa(self) -> float:
        return self.hectopascals

    @property
    def mb(self) -> float:
        return self.hectopascals

    @property
    def pa(self) -> float:
        return self.hectopascals * 100.0

    @property
    def inhg(self) -> float:
        return self.hectopascals / HPA_PER_INHG

    @classmethod
    def from_hpa(cls, value: float | int) -> "Pressure":
        return cls(_finite_float(value, "Pressure"))

    @classmethod
    def from_mb(cls, value: float | int) -> "Pressure":
        return cls.from_hpa(value)

    @classmethod
    def from_pa(cls, value: float | int) -> "Pressure":
        return cls(_finite_float(value, "Pressure") / 100.0)

    @classmethod
    def from_inhg(cls, value: float | int) -> "Pressure":
        return cls(_finite_float(value, "Pressure") * HPA_PER_INHG)

    @classmethod
    def from_unit(cls, value: float | int, unit: str) -> "Pressure":
        norm = _normalize_unit(unit)
        if norm in {"hpa", "mb", "mbar", "wmounit:hpa"}:
            return cls.from_hpa(value)
        if norm in {"pa", "pascal", "pascals", "wmounit:pa"}:
            return cls.from_pa(value)
        if norm in {"inhg", "in_hg", "wmounit:inhg"}:
            return cls.from_inhg(value)
        raise ValueError(f"Unsupported pressure unit: {unit!r}")

    @classmethod
    def from_optional(cls, value: Any, unit: str | None) -> "Pressure | None":
        if value is None:
            return None
        if not unit:
            raise ValueError("Explicit pressure unit is required when value is present")
        return cls.from_unit(value, unit)


__all__ = [
    "CANONICAL_METRIC_UNITS",
    "CARDINAL_DIRECTIONS",
    "HPA_PER_INHG",
    "METERS_PER_FOOT",
    "METERS_PER_INCH",
    "MPS_PER_KMH",
    "MPS_PER_KNOT",
    "MPS_PER_MPH",
    "Length",
    "Pressure",
    "Speed",
    "Temperature",
    "degrees_to_cardinal",
]
