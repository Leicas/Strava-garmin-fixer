"""What a merged FIT must keep from the original Garmin activity so it is
still recognisably the same activity: sport, device, local time, title.

Pure: dicts and dataclasses in, kwargs for ``merge_streams_to_fit`` out.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.garmin.fitparse import ParsedFit

# FIT sub_sport ids for rides that never left the room.
_VIRTUAL_SUB_SPORTS = frozenset({5, 6, 58})  # spin, indoor_cycling, virtual_activity
# Real UTC offsets span -12h..+14h; anything else is a parsing accident.
_MAX_UTC_OFFSET_S = 14 * 3600


def _parse_naive(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace(" ", "T")).replace(tzinfo=None)
    except ValueError:
        return None


def local_utc_offset_s(summary: dict[str, Any] | None) -> int | None:
    """The rider's UTC offset in seconds, from Garmin Connect's own
    startTimeLocal / startTimeGMT pair.

    Garmin otherwise guesses the timezone from GPS — which for Zwift is
    Watopia, i.e. the Solomon Islands (UTC+11)."""
    if not summary:
        return None
    for src in (summary.get("summaryDTO"), summary):
        if not isinstance(src, dict):
            continue
        local = _parse_naive(src.get("startTimeLocal"))
        gmt = _parse_naive(src.get("startTimeGMT"))
        if local is None or gmt is None:
            continue
        # Timezones sit on quarter hours; rounding absorbs sub-second noise.
        offset = round((local - gmt).total_seconds() / 900) * 900
        if abs(offset) <= _MAX_UTC_OFFSET_S:
            return int(offset)
    return None


@dataclass(frozen=True)
class MergeIdentity:
    sport: int | None
    sub_sport: int | None
    manufacturer: int | None
    product: int | None
    local_utc_offset_s: int | None
    name: str | None

    @property
    def is_virtual(self) -> bool:
        return self.sub_sport in _VIRTUAL_SUB_SPORTS

    def for_garmin(self) -> dict[str, Any]:
        """Kwargs for the FIT uploaded back to Garmin Connect."""
        return {
            "sport": self.sport,
            "sub_sport": self.sub_sport,
            "local_utc_offset_s": self.local_utc_offset_s,
        }

    def for_dreeve(self) -> dict[str, Any]:
        """Kwargs for the FIT handed to Dreeve: also the device, and — for
        virtual rides, whose title is the route — the name. Outdoor rides keep
        Dreeve's own time-of-day naming."""
        return {
            **self.for_garmin(),
            "manufacturer": self.manufacturer,
            "product": self.product,
            "workout_name": self.name if self.is_virtual else None,
        }


def merge_identity(
    parsed: ParsedFit, summary: dict[str, Any] | None, activity_name: str | None
) -> MergeIdentity:
    return MergeIdentity(
        sport=parsed.sport_id,
        sub_sport=parsed.sub_sport_id,
        manufacturer=parsed.manufacturer_id,
        product=parsed.product_id,
        local_utc_offset_s=local_utc_offset_s(summary),
        name=(activity_name or "").strip() or None,
    )
