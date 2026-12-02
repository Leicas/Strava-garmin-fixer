"""Tests for the Garmin activity preview shaping and the duplicate-upload
classification that stops the poller re-merging its own output."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.garmin.activity_view import MAX_POINTS, build_activity_view
from app.garmin.fitparse import ParsedFit
from app.garmin.worker import _is_duplicate_upload

_START = datetime(2026, 8, 20, 10, 0, 0, tzinfo=timezone.utc)


def _parsed(n: int = 61, *, with_distance: bool = True, with_gps: bool = True) -> ParsedFit:
    """A straight northbound ride at 10 m/s, 1 Hz, climbing 0.5 m/s."""
    times = [float(i) for i in range(n)]
    # 10 m north per second: 1 degree of latitude is ~111.2 km.
    latlng = [[45.0 + i * 10 / 111_195.0, -73.0] for i in range(n)] if with_gps else [None] * n
    streams = {
        "time": {"data": times},
        "latlng": {"data": latlng},
        "distance": {"data": [i * 10.0 for i in range(n)] if with_distance else [None] * n},
        "velocity_smooth": {"data": [10.0] * n},
        "cadence": {"data": [0.0] + [90.0] * (n - 1)},
        "temp": {"data": [20.0] * n},
        "altitude": {"data": [100.0 + i * 0.5 for i in range(n)]},
        "heartrate": {"data": [None] * n},
    }
    return ParsedFit(streams=streams, start_time=_START, record_count=n, sport="cycling")


def test_stats_computed_from_streams():
    view = build_activity_view(_parsed())
    st = view["stats"]
    assert st["distance_m"] == pytest.approx(600.0)
    assert st["elapsed_s"] == pytest.approx(60.0)
    assert st["moving_s"] == pytest.approx(60.0)
    assert st["avg_speed_ms"] == pytest.approx(10.0)
    assert st["max_speed_ms"] == pytest.approx(10.0)
    assert st["elevation_gain_m"] == pytest.approx(30.0, abs=1.0)
    # The zero-cadence first sample (coasting) must not drag the average down.
    assert st["avg_cadence"] == pytest.approx(90.0)
    assert st["avg_hr"] is None and st["max_hr"] is None
    assert view["has_gps"] is True


def test_connect_summary_wins_over_computed_values():
    summary = {"summaryDTO": {"distance": 1234.5, "movingDuration": 55.0, "averageHR": 141.0}}
    st = build_activity_view(_parsed(), summary)["stats"]
    assert st["distance_m"] == 1234.5
    assert st["moving_s"] == 55.0
    assert st["avg_hr"] == 141.0


def test_distance_falls_back_to_gps_when_stream_missing():
    view = build_activity_view(_parsed(with_distance=False))
    assert view["stats"]["distance_m"] == pytest.approx(600.0, rel=0.01)
    assert view["series"]["dist_km"][-1] == pytest.approx(0.6, rel=0.01)


def test_no_gps_activity():
    view = build_activity_view(_parsed(with_gps=False))
    assert view["has_gps"] is False
    assert view["stats"]["distance_m"] == pytest.approx(600.0)


def test_series_downsampled_and_keeps_last_point():
    n = MAX_POINTS * 4 + 7
    series = build_activity_view(_parsed(n))["series"]
    assert len(series["t"]) <= MAX_POINTS + 1
    assert series["t"][-1] == float(n - 1)
    assert {len(v) for v in series.values()} == {len(series["t"])}
    assert series["speed_kmh"][0] == pytest.approx(36.0)


def test_duplicate_upload_classification():
    dup = RuntimeError("API Error 409 - {'code': 202, 'content': 'Duplicate Activity.'}")
    assert _is_duplicate_upload(dup)
    assert not _is_duplicate_upload(RuntimeError("Garmin upload returned HTTP 204"))
    assert not _is_duplicate_upload(TimeoutError("did not appear on Garmin within 180s"))


def test_poller_waits_for_heart_rate_then_gives_up():
    from datetime import timedelta

    from app.config import settings
    from app.garmin.poller import still_waiting_for_hr

    now = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
    limit = settings.garmin_poll_wait_for_hr_hours
    assert 0 < limit < settings.garmin_poll_lookback_hours
    recent = now - timedelta(hours=3)
    assert still_waiting_for_hr(recent, now, has_match=False)
    # The watch has synced: merge now, however young the activity is.
    assert not still_waiting_for_hr(recent, now, has_match=True)
    # Never synced: deliver without HR rather than never.
    assert not still_waiting_for_hr(now - timedelta(hours=limit, minutes=1), now, has_match=False)
