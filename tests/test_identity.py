"""A merged FIT must stay recognisably the same activity as its original:
a Zwift ride stays a virtual ride, keeps its title and the rider's timezone."""

from __future__ import annotations

from datetime import datetime, timezone

from fit_tool.fit_file import FitFile
from fit_tool.profile.messages.activity_message import ActivityMessage
from fit_tool.profile.messages.workout_message import WorkoutMessage

from app.garmin.fitparse import parse_fit_streams
from app.garmin.identity import local_utc_offset_s, merge_identity
from app.merge import merge_streams_to_fit

_TCX = b"""<?xml version="1.0"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
<Activities><Activity Sport="Biking"><Lap>
<Track>
<Trackpoint><Time>2026-12-02T03:29:11Z</Time><HeartRateBpm><Value>120</Value></HeartRateBpm></Trackpoint>
<Trackpoint><Time>2026-12-02T03:29:21Z</Time><HeartRateBpm><Value>125</Value></HeartRateBpm></Trackpoint>
<Trackpoint><Time>2026-12-02T03:29:31Z</Time><HeartRateBpm><Value>130</Value></HeartRateBpm></Trackpoint>
</Track></Lap></Activity></Activities></TrainingCenterDatabase>
"""
_START = datetime(2026, 12, 2, 3, 29, 11, tzinfo=timezone.utc)
_STREAMS = {
    "time": {"data": [0, 10, 20]},
    "latlng": {"data": [[-11.63, 166.97], [-11.631, 166.97], [-11.632, 166.97]]},  # Watopia
    "distance": {"data": [0.0, 111.2, 222.4]},
    "velocity_smooth": {"data": [0.0, 11.12, 11.12]},
    "cadence": {"data": [80, 82, 84]},
}
_ZWIFT, _CYCLING, _VIRTUAL = 260, 2, 58
_FIT_EPOCH = 631_065_600


def _merge(**kwargs) -> bytes:
    return merge_streams_to_fit(
        strava_streams=_STREAMS, strava_start_time=_START, source_tcx=_TCX,
        activity_name="x", **kwargs,
    ).fit_bytes


def _zwift_original() -> bytes:
    """Stand-in for the FIT Zwift pushes to Garmin Connect."""
    return _merge(sport=_CYCLING, sub_sport=_VIRTUAL, manufacturer=_ZWIFT, product=0)


def _messages(fit: bytes, kind: type) -> list:
    return [r.message for r in FitFile.from_bytes(fit).records if isinstance(r.message, kind)]


def test_utc_offset_from_garmin_summary():
    est = {"summaryDTO": {"startTimeLocal": "2026-12-01T22:29:11.0",
                          "startTimeGMT": "2026-12-02T03:29:11.0"}}
    assert local_utc_offset_s(est) == -5 * 3600
    # The list endpoint uses a space separator and puts the pair at top level.
    assert local_utc_offset_s({"startTimeLocal": "2026-07-01 18:00:57",
                               "startTimeGMT": "2026-07-01 22:00:57"}) == -4 * 3600
    assert local_utc_offset_s(None) is None
    assert local_utc_offset_s({"summaryDTO": {"startTimeGMT": "2026-12-02T03:29:11.0"}}) is None
    # A nonsense pair must not turn into a 3-day offset written to the file.
    assert local_utc_offset_s({"startTimeLocal": "2026-12-05 00:00:00",
                               "startTimeGMT": "2026-12-02 00:00:00"}) is None


def test_parser_surfaces_original_identity():
    parsed = parse_fit_streams(_zwift_original())
    assert (parsed.sport_id, parsed.sub_sport_id) == (_CYCLING, _VIRTUAL)
    assert parsed.manufacturer_id == _ZWIFT


def test_zwift_ride_stays_virtual_after_merge():
    parsed = parse_fit_streams(_zwift_original())
    summary = {"summaryDTO": {"startTimeLocal": "2026-12-01T22:29:11.0",
                              "startTimeGMT": "2026-12-02T03:29:11.0"}}
    ident = merge_identity(parsed, summary, "Zwift - Loop de Loop in Watopia")
    assert ident.is_virtual

    garmin = parse_fit_streams(_merge(**ident.for_garmin()))
    assert (garmin.sport_id, garmin.sub_sport_id) == (_CYCLING, _VIRTUAL)
    # The Garmin copy keeps the DEVELOPMENT file id so it can coexist with the
    # original until that one is deleted.
    assert garmin.manufacturer_id != _ZWIFT
    assert _messages(_merge(**ident.for_garmin()), WorkoutMessage) == []

    dreeve_fit = _merge(**ident.for_dreeve())
    dreeve = parse_fit_streams(dreeve_fit)
    assert (dreeve.sub_sport_id, dreeve.manufacturer_id) == (_VIRTUAL, _ZWIFT)
    assert [w.workout_name for w in _messages(dreeve_fit, WorkoutMessage)] == [
        "Zwift - Loop de Loop in Watopia"
    ]

    activity = _messages(dreeve_fit, ActivityMessage)[0]
    utc_s = int(activity.timestamp) // 1000
    assert int(activity.local_timestamp) + _FIT_EPOCH - utc_s == -5 * 3600


def test_outdoor_ride_keeps_dreeve_naming():
    parsed = parse_fit_streams(_merge(sport=_CYCLING, sub_sport=7, manufacturer=1, product=3558))
    ident = merge_identity(parsed, None, "Montreal Cyclisme")
    assert not ident.is_virtual
    assert ident.for_dreeve()["workout_name"] is None
    assert ident.for_dreeve()["manufacturer"] == 1


def test_defaults_are_byte_identical_to_before():
    assert _merge() == _merge(sport=None, sub_sport=None, manufacturer=None,
                              local_utc_offset_s=None, workout_name=None)
    plain = parse_fit_streams(_merge())
    assert (plain.sport_id, plain.sub_sport_id) == (_CYCLING, 0)


def test_power_survives_merge_including_zeros():
    streams = {**_STREAMS, "watts": {"data": [0, 250, 310]}}
    fit = merge_streams_to_fit(
        strava_streams=streams, strava_start_time=_START, source_tcx=_TCX, activity_name="x",
    ).fit_bytes
    parsed = parse_fit_streams(fit)
    assert parsed.streams["watts"]["data"] == [0.0, 250.0, 310.0]
    assert parsed.streams["heartrate"]["data"] == [120.0, 125.0, 130.0]

    from app.garmin.activity_view import build_activity_view

    view = build_activity_view(parsed)
    assert view["stats"]["avg_power_w"] == 560 / 3
    assert view["stats"]["max_power_w"] == 310.0
    assert view["series"]["power"] == [0.0, 250.0, 310.0]


def test_no_power_stream_writes_no_power():
    parsed = parse_fit_streams(_merge())
    assert parsed.streams["watts"]["data"] == [None, None, None]
