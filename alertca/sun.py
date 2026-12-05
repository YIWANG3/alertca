"""Solar position and sunrise/sunset (NOAA algorithm; accurate to about a minute)."""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

HORIZON_DEG = -0.833  # sun's upper limb on the horizon, with standard refraction


def solar_position(when: datetime, lat: float, lon: float) -> tuple[float, float]:
    """Return (azimuth, elevation) in degrees. Azimuth is clockwise from north."""
    t = when.astimezone(timezone.utc)
    jd = t.timestamp() / 86400.0 + 2440587.5
    jc = (jd - 2451545.0) / 36525.0

    mean_long = (280.46646 + jc * (36000.76983 + jc * 0.0003032)) % 360
    mean_anom = 357.52911 + jc * (35999.05029 - 0.0001537 * jc)
    ecc = 0.016708634 - jc * (0.000042037 + 0.0000001267 * jc)
    m = math.radians(mean_anom)
    center = (math.sin(m) * (1.914602 - jc * (0.004817 + 0.000014 * jc))
              + math.sin(2 * m) * (0.019993 - 0.000101 * jc)
              + math.sin(3 * m) * 0.000289)
    omega = math.radians(125.04 - 1934.136 * jc)
    app_long = mean_long + center - 0.00569 - 0.00478 * math.sin(omega)
    mean_obliq = 23 + (26 + (21.448 - jc * (46.815 + jc * (0.00059 - jc * 0.001813))) / 60) / 60
    obliq = math.radians(mean_obliq + 0.00256 * math.cos(omega))
    decl = math.asin(math.sin(obliq) * math.sin(math.radians(app_long)))

    y = math.tan(obliq / 2) ** 2
    l0 = math.radians(mean_long)
    eq_time = 4 * math.degrees(
        y * math.sin(2 * l0) - 2 * ecc * math.sin(m)
        + 4 * ecc * y * math.sin(m) * math.cos(2 * l0)
        - 0.5 * y * y * math.sin(4 * l0) - 1.25 * ecc * ecc * math.sin(2 * m))

    minutes = t.hour * 60 + t.minute + t.second / 60 + t.microsecond / 6e7
    true_solar = (minutes + eq_time + 4 * lon) % 1440
    hour_angle = true_solar / 4 - 180

    phi = math.radians(lat)
    cos_zen = (math.sin(phi) * math.sin(decl)
               + math.cos(phi) * math.cos(decl) * math.cos(math.radians(hour_angle)))
    zen = math.acos(max(-1.0, min(1.0, cos_zen)))
    elevation = 90 - math.degrees(zen)

    denom = math.cos(phi) * math.sin(zen)
    if abs(denom) < 1e-9:
        azimuth = 180.0
    else:
        cos_az = (math.sin(phi) * math.cos(zen) - math.sin(decl)) / denom
        a = math.degrees(math.acos(max(-1.0, min(1.0, cos_az))))
        azimuth = (a + 180) % 360 if hour_angle > 0 else (540 - a) % 360
    return azimuth, elevation


def _elev(t: datetime, lat: float, lon: float) -> float:
    return solar_position(t, lat, lon)[1]


def solar_noon(day: date, lat: float, lon: float, tz: str) -> datetime:
    """Time of highest sun on the given local date (ternary search around local noon)."""
    lo = datetime.combine(day, time(9), tzinfo=ZoneInfo(tz)).astimezone(timezone.utc)
    hi = lo + timedelta(hours=7)
    for _ in range(60):
        m1 = lo + (hi - lo) / 3
        m2 = hi - (hi - lo) / 3
        if _elev(m1, lat, lon) < _elev(m2, lat, lon):
            lo = m1
        else:
            hi = m2
    return lo + (hi - lo) / 2


def sun_event(day: date, lat: float, lon: float, tz: str, kind: str) -> datetime | None:
    """UTC time of sunrise or sunset on the local date, or None (polar day/night)."""
    noon = solar_noon(day, lat, lon, tz)
    if kind == "sunrise":
        lo, hi = noon - timedelta(hours=12), noon
    elif kind == "sunset":
        lo, hi = noon, noon + timedelta(hours=12)
    else:
        raise ValueError(kind)
    f_lo = _elev(lo, lat, lon) - HORIZON_DEG
    f_hi = _elev(hi, lat, lon) - HORIZON_DEG
    if f_lo * f_hi > 0:
        return None
    for _ in range(40):
        mid = lo + (hi - lo) / 2
        f_mid = _elev(mid, lat, lon) - HORIZON_DEG
        if (f_mid > 0) == (f_hi > 0):
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + (hi - lo) / 2).replace(microsecond=0)
