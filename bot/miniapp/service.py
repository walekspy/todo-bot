"""Shared task operations for the miniapp: schedule/complete/snooze/cancel."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from croniter import croniter

from bot.db.models import Task, TaskStatus
from bot.db.repository import EventRepo, MealRepo, TaskRepo, UserRepo
from bot.handlers.meals import _schedule_task
from bot.tz_utils import get_user_tz_name


async def get_tz(conn, config, user_id: int) -> ZoneInfo:
    name = await get_user_tz_name(UserRepo(conn), user_id, config.timezone)
    return ZoneInfo(name)


async def schedule(scheduler, bot, config, task_repo: TaskRepo, task: Task) -> None:
    await _schedule_task(scheduler, task, bot, task_repo, config)


async def complete_task(conn, scheduler, bot, config, task: Task) -> datetime | None:
    """Mark done; recurring series advances (same rules as bot callbacks).

    Returns next local remind datetime for recurring tasks, else None.
    """
    repo = TaskRepo(conn)
    await EventRepo(conn).log(task, "done")
    if not task.recurrence:
        await repo.update_status(task.id, TaskStatus.DONE)
        return None
    tz = await get_tz(conn, config, task.owner_id)
    now = datetime.now(tz)
    cron = croniter(task.recurrence, now)
    next_dt = cron.get_next(datetime)
    while next_dt <= now:
        next_dt = cron.get_next(datetime)
    if task.anchor_meal:
        from bot.meals import snap_next_to_default_anchor
        overrides = await MealRepo(conn).get_default_times(task.owner_id)
        next_dt = snap_next_to_default_anchor(task, next_dt, tz, overrides)
        if next_dt <= now:
            next_dt = next_dt + timedelta(days=1)
    next_utc = next_dt.astimezone(timezone.utc)
    await repo.reschedule(task.id, next_utc)
    task.remind_at = next_utc
    await schedule(scheduler, bot, config, repo, task)
    return next_dt


async def snooze_task(conn, scheduler, bot, config, task: Task, minutes: int) -> datetime:
    repo = TaskRepo(conn)
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    await repo.snooze(task.id, until)
    await EventRepo(conn).log(task, "snooze")
    task.remind_at = until  # schedule the wake-up at the snoozed time
    await schedule(scheduler, bot, config, repo, task)
    return until


async def cancel_task(conn, task: Task) -> None:
    await TaskRepo(conn).update_status(task.id, TaskStatus.CANCELLED)
    await EventRepo(conn).log(task, "cancel")
