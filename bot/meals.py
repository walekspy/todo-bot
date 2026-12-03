"""Meal anchors: breakfast/lunch/dinner act as movable time references.

Tasks with anchor_meal set remind at <meal time> + anchor_offset_min.
- Without any user input the default usual times apply (weekdays AND
  weekends alike), so reminders ALWAYS fire — logging a meal is optional.
- Tapping a /meals button logs the actual time and shifts today's
  still-pending anchored reminders accordingly (never duplicates fired ones).
"""
import logging
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

MEALS = ("breakfast", "lunch", "dinner")
MEAL_LABELS = {"breakfast": "🍳 Завтрак", "lunch": "🍲 Обед", "dinner": "🍽 Ужин"}


def default_meal_time(meal: str, overrides: dict | None = None) -> tuple[int, int]:
    """Usual local (hour, minute) of a meal.

    Resolution order: user's own setting (DB) → env → built-in default.
    """
    raw = None
    if overrides and overrides.get(meal):
        raw = overrides[meal]
    if raw is None:
        env_key = f"MEAL_{meal.upper()}_DEFAULT"
        raw = os.getenv(env_key, {"breakfast": "08:00", "lunch": "13:00", "dinner": "19:00"}[meal])
    try:
        h, m = raw.split(":")
        return int(h), int(m)
    except Exception:
        return {"breakfast": (8, 0), "lunch": (13, 0), "dinner": (19, 0)}[meal]


def default_anchor_dt(meal: str, day, tz: ZoneInfo, offset_min: int = 0, overrides: dict | None = None) -> datetime:
    """Default anchor datetime (local-aware) for a meal on a given local date."""
    h, m = default_meal_time(meal, overrides)
    return datetime(day.year, day.month, day.day, h, m, tzinfo=tz) + timedelta(minutes=offset_min)


async def effective_anchor_dt(meal_repo, owner_id: int, meal: str, day, tz: ZoneInfo, offset_min: int = 0) -> datetime:
    """Actual logged meal time if the user tapped a button, else the default."""
    entries = await meal_repo.get_for_date(owner_id, day.isoformat())
    entry = entries.get(meal)
    if entry is not None:
        return entry.eaten_at.astimezone(tz) + timedelta(minutes=offset_min)
    return default_anchor_dt(meal, day, tz, offset_min)


async def reschedule_anchored_tasks(task_repo, scheduler, bot, config, owner_id: int,
                                    meal: str, eaten_at_utc: datetime, tz: ZoneInfo) -> list:
    """Shift today's pending anchored reminders after a meal is logged.

    Returns list of (task, new_local_dt) actually rescheduled.
    Already DONE/CANCELLED tasks are untouched (no duplicate reminders).
    """
    from bot.scheduler.jobs import task_reminder_job

    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)
    today = now_local.date()
    shifted = []
    tasks = await task_repo.list_anchored_for_meal(owner_id, meal)
    for task in tasks:
        if not task.remind_at:
            continue
        if task.anchor_offset_min < 0:
            # "Before meal" reminder: shifting it after the meal was logged
            # is pointless — it was due BEFORE eating. Leave it as scheduled.
            logger.info("meals: task %s skipped (before-meal reminder)", task.id)
            continue
        # Only today's occurrences: a recurring task already advanced to a
        # future day must keep its schedule.
        if task.remind_at.astimezone(tz).date() != today:
            continue
        new_local = eaten_at_utc.astimezone(tz) + timedelta(minutes=task.anchor_offset_min)
        new_utc = new_local.astimezone(timezone.utc)
        if new_utc <= now_utc:
            # Meal logged late: fire soon instead of skipping the reminder.
            new_utc = now_utc + timedelta(minutes=1)
            new_local = new_utc.astimezone(tz)
        await task_repo.reschedule(task.id, new_utc)
        if scheduler is not None:
            scheduler.add_job(
                task_reminder_job,
                trigger="date",
                run_date=new_utc,
                id=f"reminder_{task.id}",
                replace_existing=True,
                kwargs={
                    "task_id": task.id, "bot": bot, "task_repo": task_repo,
                    "config": config, "scheduler": scheduler,
                },
            )
        shifted.append((task, new_local))
        logger.info("meals: task %s shifted to %s after %s logged", task.id, new_local, meal)
    return shifted


def snap_next_to_default_anchor(task, next_local: datetime, tz: ZoneInfo, overrides: dict | None = None) -> datetime:
    """For recurring anchored tasks: keep the recurrence's next DATE but snap
    the time-of-day back to the default anchor (a shifted meal today must not
    permanently move the series)."""
    if not task.anchor_meal:
        return next_local
    return default_anchor_dt(task.anchor_meal, next_local.date(), tz, task.anchor_offset_min, overrides)
