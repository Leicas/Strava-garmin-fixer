"""Background poller: Garmin Connect has no webhooks for personal accounts,
so this replaces the Strava push subscription as the automatic trigger.

Every ``settings.garmin_poll_minutes`` it lists recent Garmin activities and
enqueues a merge job for each one that is new (within the lookback window),
not already processed, and not already in flight. Respects the same
``auto_merge_enabled`` dashboard toggle as the Strava webhook did.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import structlog

from app import jobs
from app.config import settings
from app.db import connect
from app.garmin.client import GarminClient, GarminNotConfigured, parse_start_gmt
from app.google_health.client import GoogleHealthClient

log = structlog.get_logger()

# A failing activity is retried on later ticks (transient Garmin / Google
# errors are common), but only this many times. Past that it needs a human:
# trigger it by hand from /garmin.
MAX_AUTO_ATTEMPTS = 3


async def _auto_merge_enabled() -> bool:
    async with connect() as db:
        row = await (await db.execute(
            "SELECT value FROM settings WHERE key = 'auto_merge_enabled'"
        )).fetchone()
    return (row["value"] if row else "true").strip().lower() in ("1", "true", "yes", "on")


def still_waiting_for_hr(started: datetime, now: datetime, has_match: bool) -> bool:
    """True while an activity with no Google Health match is young enough
    that the watch may still sync its heart rate."""
    if has_match:
        return False
    return now - started < timedelta(hours=settings.garmin_poll_wait_for_hr_hours)


async def _has_google_match(started: datetime) -> bool:
    """Any failure counts as a match: the worker then runs and reports the
    real problem (not connected, API down) instead of the poller silently
    sitting on the activity."""
    try:
        async with GoogleHealthClient.open() as gh:
            return bool(await gh.find_near(started, window_minutes=120))
    except Exception as exc:  # noqa: BLE001 - see docstring
        log.info("garmin_poll.google_check_failed", err=str(exc)[:200])
        return True


async def poll_once() -> int:
    """One poll pass. Returns the number of jobs enqueued. Raises on
    Garmin/API errors — the loop catches and logs."""
    if not await _auto_merge_enabled():
        log.debug("garmin_poll.disabled_by_setting")
        return 0

    async with GarminClient.open() as gc:
        activities = await gc.list_recent_activities(limit=15)

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=settings.garmin_poll_lookback_hours)
    # Grace period: leave fresh activities alone so the watch has time to
    # sync its HR/GPS to Google Health before we decide merged-vs-passthrough.
    ripe_before = now - timedelta(minutes=settings.garmin_poll_min_age_minutes)
    enqueued = 0
    for a in activities:
        gid_raw = a.get("activityId")
        if gid_raw is None:
            continue
        gid = int(gid_raw)
        started = parse_start_gmt(a)
        if started is None or started < cutoff or started > ripe_before:
            continue
        if await jobs.is_already_processed(gid, source=jobs.SOURCE_GARMIN):
            continue
        if await jobs.has_active_job(gid, source=jobs.SOURCE_GARMIN):
            continue
        if await jobs.failed_job_count(gid, source=jobs.SOURCE_GARMIN) >= MAX_AUTO_ATTEMPTS:
            log.debug("garmin_poll.retry_cap_reached", garmin_id=gid)
            continue
        if now - started < timedelta(hours=settings.garmin_poll_wait_for_hr_hours):
            if still_waiting_for_hr(started, now, await _has_google_match(started)):
                log.info("garmin_poll.waiting_for_hr", garmin_id=gid,
                         age_min=int((now - started).total_seconds() // 60))
                continue
        job_id = await jobs.enqueue(
            gid,
            trigger="poller",
            mode=settings.garmin_poll_mode,
            source=jobs.SOURCE_GARMIN,
        )
        log.info("garmin_poll.enqueued", garmin_id=gid, job_id=job_id,
                 name=a.get("activityName"))
        enqueued += 1
        from app.worker import run_merge_job

        await run_merge_job(job_id)
    return enqueued


async def poll_loop() -> None:
    """Run forever. Started from the app lifespan when polling is enabled."""
    interval_s = max(60, settings.garmin_poll_minutes * 60)
    log.info("garmin_poll.start", interval_s=interval_s,
             mode=settings.garmin_poll_mode,
             lookback_hours=settings.garmin_poll_lookback_hours)
    await asyncio.sleep(5)  # let startup finish before the first pass
    while True:
        try:
            n = await poll_once()
            if n:
                log.info("garmin_poll.pass_done", enqueued=n)
        except GarminNotConfigured as exc:
            log.warning("garmin_poll.not_configured", err=str(exc))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the loop must survive anything
            log.exception("garmin_poll.pass_failed")
        await asyncio.sleep(interval_s)
