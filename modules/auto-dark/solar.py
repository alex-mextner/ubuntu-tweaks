"""Sunrise and sunset from a position: the NOAA / Wikipedia "sunrise equation", stdlib only.

Accessed via: ``auto_dark_lib`` asks ``sun_events(day, latitude, longitude)`` for the local calendar day of the
moment it decides on and, to name the next switch, for the days after it.

Accuracy: about a minute at temperate latitudes, a few near the polar circles (it ignores refraction beyond the
fixed -0.833 degree horizon and the equation of time's small terms). A light/dark switch does not need more.

Public API: ``Sun(rise, set, always)``: ``rise`` and ``set`` are aware UTC datetimes, ``None`` when the sun does not
cross the horizon that day, then ``always`` is ``"day"`` (polar day) or ``"night"`` (polar night);
``sun_events(day, latitude, longitude) -> Sun``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

J2000 = 2451545.0
ORDINAL_OF_J2000 = date(2000, 1, 1).toordinal()
HORIZON_DEGREES = -0.833  # the sun's upper limb on the horizon, refraction included


@dataclass(frozen=True)
class Sun:
    rise: datetime | None
    set: datetime | None
    always: str = ""  # "day" or "night" when the sun neither rises nor sets that day


def _julian_to_utc(julian: float) -> datetime:
    return datetime(2000, 1, 1, 12, tzinfo=UTC) + timedelta(days=julian - J2000)


def sun_events(day: date, latitude: float, longitude: float) -> Sun:
    """Sunrise and sunset of the solar day that belongs to ``day`` at ``longitude`` (east positive)."""
    count = day.toordinal() - ORDINAL_OF_J2000  # whole days since J2000, counted from the date's 0h UT
    mean_noon = count - longitude / 360.0
    anomaly = math.radians((357.5291 + 0.98560028 * mean_noon) % 360)
    centre = 1.9148 * math.sin(anomaly) + 0.02 * math.sin(2 * anomaly) + 0.0003 * math.sin(3 * anomaly)
    ecliptic = math.radians((math.degrees(anomaly) + centre + 180 + 102.9372) % 360)
    transit = J2000 + mean_noon + 0.0053 * math.sin(anomaly) - 0.0069 * math.sin(2 * ecliptic)
    declination = math.asin(math.sin(ecliptic) * math.sin(math.radians(23.4397)))
    phi = math.radians(latitude)
    cosine = (math.sin(math.radians(HORIZON_DEGREES)) - math.sin(phi) * math.sin(declination)) / (
        math.cos(phi) * math.cos(declination)
    )
    if cosine >= 1:
        return Sun(None, None, "night")
    if cosine <= -1:
        return Sun(None, None, "day")
    half_day = math.degrees(math.acos(cosine)) / 360.0
    return Sun(_julian_to_utc(transit - half_day), _julian_to_utc(transit + half_day))
