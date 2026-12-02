"""Shape a parsed Garmin FIT (+ optional Connect summary) for the activity
preview page: headline stats and down-sampled series for the map and charts.

Pure and deterministic: dicts in, dicts out, no I/O.
"""

from __future__ import annotations

import math
from typing import Any

from app.garmin.fitparse import ParsedFit

# Enough for a smooth line on a full-width chart; keeps the page payload small
# even for an all-day ride recorded at 1 Hz.
MAX_POINTS = 1500
# Below this the Edge is standing at a light, not moving.
MOVING_SPEED_MS = 0.5
# Gaps longer than this are auto-pauses, not time spent riding.
MAX_SAMPLE_GAP_S = 10.0
# Barometric noise floor: only count climbs once they exceed this.
ELEVATION_HYSTERESIS_M = 1.0


def _haversine_m(a: list[float], b: list[float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371000.0 * math.asin(math.sqrt(h))


def _present(values: list[Any]) -> list[float]:
    return [float(v) for v in values if v is not None]


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _cumulative_distance(
    distance: list[float | None], latlng: list[list[float] | None]
) -> list[float | None]:
    """Distance stream in metres. Falls back to summing GPS segments when the
    FIT has no distance field (no wheel sensor and no device-computed value)."""
    if any(v is not None for v in distance):
        return distance
    out: list[float | None] = []
    total = 0.0
    prev: list[float] | None = None
    for pt in latlng:
        if pt is not None:
            if prev is not None:
                total += _haversine_m(prev, pt)
            prev = pt
            out.append(total)
        else:
            out.append(total if prev is not None else None)
    return out


def _elevation_gain(altitude: list[float | None]) -> float | None:
    alts = _present(altitude)
    if len(alts) < 2:
        return None
    gain = 0.0
    anchor = alts[0]
    for a in alts[1:]:
        if a - anchor >= ELEVATION_HYSTERESIS_M:
            gain += a - anchor
            anchor = a
        elif anchor - a >= ELEVATION_HYSTERESIS_M:
            anchor = a
    return gain


def _moving_time(times: list[float], speed: list[float | None]) -> float | None:
    if not any(v is not None for v in speed):
        return None
    moving = 0.0
    for i in range(1, len(times)):
        v = speed[i]
        dt = times[i] - times[i - 1]
        if v is not None and v >= MOVING_SPEED_MS and 0 < dt <= MAX_SAMPLE_GAP_S:
            moving += dt
    return moving


def _summary_dto(summary: dict[str, Any] | None) -> dict[str, Any]:
    if not summary:
        return {}
    dto = summary.get("summaryDTO")
    return dto if isinstance(dto, dict) else summary


def _pick(dto: dict[str, Any], *keys: str) -> float | None:
    for k in keys:
        v = dto.get(k)
        if isinstance(v, (int, float)):
            return float(v)
    return None


def build_activity_view(
    parsed: ParsedFit, summary: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return ``{"stats": {...}, "series": {...}, "has_gps": bool}``.

    Stats prefer Garmin Connect's own summary numbers (they match what the
    user sees on Connect) and fall back to values computed from the streams.
    Units: metres, seconds, m/s, bpm, rpm, watts, °C.
    """
    s = parsed.streams
    times: list[float] = [float(t) for t in (s.get("time") or {}).get("data") or []]
    n = len(times)

    def col(key: str) -> list[Any]:
        data = (s.get(key) or {}).get("data") or []
        return list(data) + [None] * (n - len(data)) if len(data) < n else list(data[:n])

    latlng = col("latlng")
    altitude = col("altitude")
    speed = col("velocity_smooth")
    heartrate = col("heartrate")
    watts = col("watts")
    cadence = col("cadence")
    temp = col("temp")
    distance = _cumulative_distance(col("distance"), latlng)

    dto = _summary_dto(summary)
    dist_vals = _present(distance)
    speed_vals = _present(speed)
    hr_vals = [v for v in _present(heartrate) if v > 0]
    cad_vals = [v for v in _present(cadence) if v > 0]
    temp_vals = _present(temp)
    # Zeros count: average power includes coasting, unlike cadence.
    power_vals = _present(watts)

    elapsed = _pick(dto, "elapsedDuration", "duration") or (times[-1] if times else None)
    moving = _pick(dto, "movingDuration") or _moving_time(times, speed)
    total_distance = _pick(dto, "distance") or (dist_vals[-1] if dist_vals else None)
    avg_speed = _pick(dto, "averageMovingSpeed", "averageSpeed")
    if avg_speed is None and total_distance and (moving or elapsed):
        avg_speed = total_distance / (moving or elapsed)  # type: ignore[operator]

    stats = {
        "distance_m": total_distance,
        "elapsed_s": elapsed,
        "moving_s": moving,
        "avg_speed_ms": avg_speed,
        "max_speed_ms": _pick(dto, "maxSpeed") or (max(speed_vals) if speed_vals else None),
        "elevation_gain_m": _pick(dto, "elevationGain") or _elevation_gain(altitude),
        "avg_hr": _pick(dto, "averageHR") or _mean(hr_vals),
        "max_hr": _pick(dto, "maxHR") or (max(hr_vals) if hr_vals else None),
        "avg_cadence": _pick(
            dto, "averageBikeCadence", "averageBikingCadenceInRevPerMinute",
            "averageRunCadence",
        ) or _mean(cad_vals),
        "avg_power_w": _pick(dto, "averagePower") or _mean(power_vals),
        "max_power_w": _pick(dto, "maxPower") or (max(power_vals) if power_vals else None),
        "norm_power_w": _pick(dto, "normalizedPower"),
        "avg_temp_c": _pick(dto, "averageTemperature") or _mean(temp_vals),
        "calories": _pick(dto, "calories"),
        "records": n,
    }

    stride = max(1, math.ceil(n / MAX_POINTS))
    idx = list(range(0, n, stride))
    if idx and idx[-1] != n - 1:
        idx.append(n - 1)

    def take(values: list[Any], scale: float = 1.0, digits: int = 1) -> list[float | None]:
        return [
            round(float(values[i]) * scale, digits) if values[i] is not None else None
            for i in idx
        ]

    series = {
        "t": [round(times[i], 1) for i in idx],
        "dist_km": take(distance, 0.001, 3),
        "lat": [round(latlng[i][0], 6) if latlng[i] else None for i in idx],
        "lon": [round(latlng[i][1], 6) if latlng[i] else None for i in idx],
        "alt": take(altitude),
        "speed_kmh": take(speed, 3.6),
        "hr": take(heartrate, 1.0, 0),
        "power": take(watts, 1.0, 0),
        "cadence": take(cadence, 1.0, 0),
        "temp": take(temp),
    }
    return {
        "stats": stats,
        "series": series,
        "has_gps": any(v is not None for v in series["lat"]),
    }
