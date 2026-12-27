from __future__ import annotations

import pytest

from weatherstation_units import CANONICAL_METRIC_UNITS, Length, Pressure, Speed, Temperature, degrees_to_cardinal


def test_temperature_conversions_and_units() -> None:
    freezing = Temperature.from_f(32.0)
    assert freezing.c == pytest.approx(0.0)
    assert freezing.f == pytest.approx(32.0)
    assert freezing.k == pytest.approx(273.15)

    assert Temperature.from_unit(212.0, "°F").c == pytest.approx(100.0)
    assert Temperature.from_unit(20.0, "wmoUnit:degC").c == pytest.approx(20.0)
    assert Temperature.from_unit(273.15, "K").c == pytest.approx(0.0)
    assert Temperature.from_optional(None, None) is None

    assert Temperature.from_c(-5.0) < Temperature.from_c(0.0)

    with pytest.raises(ValueError):
        Temperature.from_unit(10.0, "rankine")
    with pytest.raises(ValueError):
        Temperature.from_optional(10.0, None)
    with pytest.raises(ValueError):
        Temperature.from_c(float("nan"))


def test_length_conversions_units_and_arithmetic() -> None:
    elev = Length.from_ft(4290)
    assert elev.m == pytest.approx(1307.592)
    assert elev.ft == pytest.approx(4290.0)

    snow = Length.from_in(10.0)
    assert snow.mm == pytest.approx(254.0)
    assert snow.cm == pytest.approx(25.4)
    assert snow.m == pytest.approx(0.254)
    assert snow.in_ == pytest.approx(10.0)

    assert Length.from_unit(5.0, "cm").mm == pytest.approx(50.0)
    assert Length.from_unit(1200.0, "wmoUnit:m").km == pytest.approx(1.2)
    assert Length.from_unit(2.0, "inch").mm == pytest.approx(50.8)
    assert Length.from_optional(None, None) is None

    diff = Length.from_in(41.5) - Length.from_in(38.0)
    assert diff.in_ == pytest.approx(3.5)
    assert (Length.from_m(1.0) + Length.from_cm(50.0)).m == pytest.approx(1.5)

    with pytest.raises(ValueError):
        Length.from_unit(1.0, "furlong")


def test_speed_and_pressure_conversions() -> None:
    wind = Speed.from_mph(10.0)
    assert wind.mps == pytest.approx(4.4704)
    assert wind.mph == pytest.approx(10.0)
    assert Speed.from_unit(36.0, "wmoUnit:km_h-1").mps == pytest.approx(10.0)
    assert Speed.from_unit(10.0, "mp/h").mph == pytest.approx(10.0)
    assert Speed.from_unit(10.0, "wmoUnit:kt").mps == pytest.approx(5.144444, rel=1e-5)

    baro = Pressure.from_pa(101325.0)
    assert baro.hpa == pytest.approx(1013.25)
    assert baro.mb == pytest.approx(1013.25)
    assert baro.inhg == pytest.approx(29.92125, rel=1e-4)
    assert Pressure.from_unit(29.92, "inHg").hpa == pytest.approx(1013.207, rel=1e-4)

    assert CANONICAL_METRIC_UNITS["temperature"] == "°C"
    assert CANONICAL_METRIC_UNITS["wind_speed"] == "m/s"
    assert CANONICAL_METRIC_UNITS["pressure"] == "hPa"


def test_degrees_to_cardinal() -> None:
    assert degrees_to_cardinal(None) is None
    assert degrees_to_cardinal(0) == "N"
    assert degrees_to_cardinal(359) == "N"
    assert degrees_to_cardinal(90) == "E"
    assert degrees_to_cardinal(112) == "ESE"
    assert degrees_to_cardinal(245) == "WSW"
    assert degrees_to_cardinal(290) == "WNW"
    with pytest.raises(ValueError):
        degrees_to_cardinal(float("nan"))
